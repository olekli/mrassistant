#!/usr/bin/env python3
"""No Gitea access. Exercise the actual trusted sync worker with local remotes."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / p) for p in ("context-services", "examples/context-runtime")]
import workspace
from mra_sessions import checkpoints as rules, git_sync
from mra_sessions.common import Fault, new_id


class Fixture:
    protocol = "file"
    repository = "demo/fixture"

    def __init__(self, path):
        self.url = str(path)
        self.available = True
        subprocess.run(["git", "init", "-q", "--bare", "--initial-branch=main", path], check=True)

    def verify(self):
        if not self.available:
            raise Fault("unavailable")

    def credentials(self):
        return {}


class Git(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "input"
        self.work.mkdir()
        self.target = Fixture(self.root / "remote")
        self.base = self.root / "store"
        self.store = git_sync.Store(self.base, self.target)

    def save(self, deleted=None, remote=None, *, auto_push=None):
        data = {
            "summary": "Rehearsal",
            "files": workspace.collect(self.work),
            "deleted": deleted or [],
            "base": self.store.head(),
        }
        if auto_push is not None:
            data["auto_push"] = auto_push
        return dict(
            id=new_id(), repository=self.target.repository, snapshot=data, remote_tip=remote
        )

    def record(self, job):
        tip, diff = self.store.checkpoint(job)
        self.assertEqual(self.store.head(), tip)
        self.assertEqual(self.store.checkpoint(job), (tip, diff))
        return dict(job, tip=tip, diff=diff)

    def remote_files(self):
        git = ["git", "-C", self.target.url]
        paths = subprocess.check_output([*git, "ls-tree", "-r", "--name-only", "main"])
        return {
            path: subprocess.check_output([*git, "show", "main:" + path])
            for path in paths.decode().splitlines()
        }

    def test_auto_push_first_snapshot_excludes_unpublished_files(self):
        for name in ("omitted.md", "deleted.md"):
            (self.work / name).write_text("Local notes\n")
        local = self.record(self.save())
        for name in ("omitted.md", "deleted.md"):
            (self.work / name).unlink()
        (self.work / "current.md").write_text("New content\n")
        job = self.save(deleted=["deleted.md"], auto_push=True)
        stale = dict(job, snapshot=dict(job["snapshot"], base=None))
        self.assertRaises(Fault, self.store.checkpoint, stale)
        result = self.record(job)
        self.assertNotIn("Local notes", result["diff"])
        self.assertIsNone(self.store.remote())
        self.store.push(result)
        self.assertEqual(self.remote_files(), {"current.md": b"New content\n"})
        self.assertEqual(self.store.head("refs/receipts/" + local["id"]), local["tip"])
        self.assertEqual(self.store.run("show", "-s", "--format=%P", result["tip"]).strip(), b"")
        self.assertRaises(Fault, self.store.push, local)

    def test_auto_push_preserves_published_files_and_explicit_deletions(self):
        for name in ("keep.md", "restore.md", "remove.md", "replace.md"):
            (self.work / name).write_text("Published\n")
        first = self.record(self.save())
        self.store.push(first)
        remote = first["tip"]
        # A local checkpoint edits and deletes published files, and adds a
        # file that must not reach the server when automatic pushes start.
        (self.work / "restore.md").unlink()
        (self.work / "remove.md").unlink()
        (self.work / "keep.md").write_text("Declined edits\n")
        (self.work / "private-note.md").write_text("Local notes\n")
        local = self.record(self.save(remote=remote, deleted=["restore.md", "remove.md"]))
        (self.work / "keep.md").unlink()
        (self.work / "private-note.md").unlink()
        (self.work / "replace.md").write_text("Updated\n")
        result = self.record(
            self.save(remote=remote, deleted=["remove.md", "private-note.md"], auto_push=True)
        )
        self.assertNotIn("Declined edits", result["diff"])
        self.assertNotIn("Local notes", result["diff"])
        self.assertIn("remove.md", result["diff"])
        self.assertEqual(self.store.remote(), remote)
        self.store.push(result)
        self.assertEqual(
            self.remote_files(),
            {"keep.md": b"Published\n", "restore.md": b"Published\n", "replace.md": b"Updated\n"},
        )
        self.assertEqual(self.store.head("refs/receipts/" + local["id"]), local["tip"])
        history = subprocess.check_output(["git", "-C", self.target.url, "rev-list", "--all"])
        self.assertEqual(history.decode().splitlines(), [result["tip"], remote])

    def test_local_only_deletion_does_not_change_the_remote(self):
        path = self.work / "current.md"
        path.write_text("Published\n")
        first = self.record(self.save(auto_push=True))
        self.store.push(first)
        remote = first["tip"]
        path.unlink()
        (self.work / "local.md").write_text("Local notes\n")
        self.record(self.save(remote=remote))
        (self.work / "local.md").unlink()
        bad = self.save(remote=remote, auto_push=True, deleted=["missing.md"])
        self.assertRaisesRegex(Fault, "conflict", self.store.checkpoint, bad)
        result = self.record(self.save(remote=remote, auto_push=True, deleted=["local.md"]))
        self.assertEqual((result["tip"], result["diff"]), (remote, ""))
        self.assertEqual(self.remote_files(), {"current.md": b"Published\n"})

    def test_auto_push_before_first_publication_accepts_a_deletion_only(self):
        path = self.work / "draft.md"
        path.write_text("Unpublished\n")
        previous = self.record(self.save())
        path.unlink()
        empty = self.record(self.save(auto_push=True, deleted=[path.name]))
        self.assertEqual(empty["diff"], "")
        self.assertEqual(self.store.tree(empty["tip"]), {})
        self.assertIsNone(self.store.remote())
        self.assertEqual(self.store.head("refs/receipts/" + previous["id"]), previous["tip"])

    def test_auto_push_rejects_implicit_deletion_and_unsafe_content(self):
        path = self.work / "kept.md"
        path.write_text("Published\n")
        initial = self.record(self.save())
        self.store.push(initial)
        path.unlink()
        path.mkdir()
        (path / "nested.md").write_text("Child\n")
        collision = self.save(remote=initial["tip"], auto_push=True)
        self.assertRaises(Fault, self.store.checkpoint, collision)
        unsafe = self.save(remote=initial["tip"], auto_push=True)
        unsafe["snapshot"]["files"] = [dict(path="kept.md", **rules.blob(b"api_key = sensitive"))]
        self.assertRaisesRegex(Fault, "invalid", self.store.checkpoint, unsafe)
        self.assertEqual(self.store.head(), initial["tip"])
        self.assertEqual(self.remote_files(), {"kept.md": b"Published\n"})

    def test_auto_push_marker_is_strict_and_bound_to_replay(self):
        (self.work / "one.md").write_text("First\n")
        job = self.save()
        original = job["snapshot"].copy()
        for value in (None, 0, 1, "true", [], {}):
            with self.subTest(value=value):
                bad = dict(job, snapshot=dict(original, auto_push=value))
                self.assertRaisesRegex(Fault, "invalid", self.store.checkpoint, bad)
        job["snapshot"]["auto_push"] = True
        self.assertRaises(Fault, rules.validate, job["snapshot"])
        extra = dict(job, snapshot=dict(job["snapshot"], extra=True))
        self.assertRaises(Fault, self.store.checkpoint, extra)
        recorded = self.record(job)
        self.assertEqual(job["snapshot"], dict(original, auto_push=True))
        self.store = git_sync.Store(self.base, self.target)
        self.assertEqual(self.record(job), recorded)
        for altered in (original, dict(original, auto_push=False)):
            self.assertRaisesRegex(
                Fault, "conflict", self.store.checkpoint, dict(job, snapshot=altered)
            )
        # With the flag explicitly off, retain prior local edits for review.
        (self.work / "one.md").unlink()
        (self.work / "two.md").write_text("Second\n")
        manual = self.record(self.save(auto_push=False))
        self.assertIn("+First", manual["diff"])
        self.assertIn("+Second", manual["diff"])
        self.assertIsNone(self.store.remote())

    def test_outage_and_restore(self):
        (self.work / "AGENTS.md").write_text("Notes\n")
        (self.work / "folder").mkdir()
        (self.work / "folder/Grüße.md").write_text("Häuser\n")
        (self.work / ".git").mkdir()
        (self.work / ".git/config").write_text("invalid! no accidental use")
        (self.work / ".env").write_text("secret")
        (self.work / "export.pdf").write_bytes(b"binary")
        self.target.available = False
        first = self.record(self.save())
        self.assertIn("Notes", first["diff"])
        self.assertNotIn("secret", first["diff"])
        self.assertNotIn("binary", first["diff"])
        self.assertRaises(Fault, self.store.push, first)
        self.assertIsNone(self.store.remote())
        self.target.available = True
        self.store.push(first)
        self.store = git_sync.Store(self.base, self.target)
        self.store.push(first)
        self.assertEqual(self.store.remote(), first["tip"])
        self.assertEqual(self.record(self.save(remote=first["tip"]))["diff"], "")
        (self.work / "AGENTS.md").write_text("Changed\n")
        (self.work / "folder/Grüße.md").unlink()
        next_job = self.record(self.save(remote=first["tip"], deleted=["folder/Grüße.md"]))
        self.assertIn("-Häuser", next_job["diff"])
        self.assertIn("+Changed", next_job["diff"])
        self.assertRaises(Fault, self.store.push, first)
        self.store.push(next_job)
        copy = self.root / "restored"
        copy.mkdir()
        self.assertEqual(self.store.restore(next_job["tip"], copy), 1)
        self.assertEqual((copy / "AGENTS.md").read_text(), "Changed\n")
        self.assertRaises(Fault, self.store.restore, next_job["tip"], copy)
        self.target.url = str(self.root / "new-remote")
        shutil.copytree(self.root / "remote", self.target.url)
        self.store.push(next_job)
        self.assertEqual(self.store.remote(), next_job["tip"])

    def test_conflict(self):
        (self.work / "test.md").write_text("Start")
        before = self.record(self.save())
        self.store.push(before)
        (self.work / "test.md").write_text("Local")
        after = self.record(self.save(remote=before["tip"]))
        (self.work / "test.md").write_text("Remote")
        other = git_sync.Store(self.root / "other", self.target)
        self.store, other = other, self.store
        divergent = self.record(self.save())
        self.store, other = other, self.store
        # A foreign writer has created a different branch history.
        fixture = Fixture(self.root / "foreign")
        other.target = fixture
        other.push(divergent)
        self.store.target = fixture
        self.assertRaises(Fault, self.store.push, after)
        self.assertEqual(self.store.remote(), divergent["tip"])
        self.assertRaises(Fault, self.store.checkpoint, dict(before, id=new_id()))
        self.assertEqual(self.store.head(), after["tip"])

    def test_only_approved_history_is_pushed(self):
        path = self.work / "notes.md"
        path.write_text("Published\n")
        initial = self.record(self.save())
        self.store.push(initial)
        path.write_text("Declined private wording\n")
        declined = self.record(self.save(remote=initial["tip"]))
        changed = dict(declined, snapshot=dict(declined["snapshot"], summary="Other"))
        self.assertRaises(Fault, self.store.checkpoint, changed)
        path.write_text("Updated\n")
        approved = self.record(self.save(remote=initial["tip"]))
        self.assertNotIn("Declined", approved["diff"])
        self.store.push(approved)
        remote = Path(self.target.url)
        history = (
            subprocess.check_output(["git", "-C", remote, "rev-list", "--all"])
            .decode()
            .splitlines()
        )
        self.assertEqual(history, [approved["tip"], initial["tip"]])
        self.assertEqual(self.store.head("refs/receipts/" + declined["id"]), declined["tip"])
        self.assertNotEqual(
            subprocess.run(
                ["git", "-C", remote, "cat-file", "-e", declined["tip"]], capture_output=True
            ).returncode,
            0,
        )

    def test_policy(self):
        for name in (
            "../escape.txt",
            "/path.txt",
            "a/../b.txt",
            "a/.env",
            "a/.git/x.md",
            "foo.git/.config",
            "downloads/hi.txt",
            "auth.json",
            "x.pdf",
            "a//b.md",
            "a/.gitea/workflows/go.yaml",
            "a.py\0.md",
        ):
            self.assertFalse(rules.allowed(name), name)
        (self.work / "read.md").write_text("Hello")
        (self.work / "sym.md").symlink_to(self.work / "read.md")
        self.assertRaises(OSError, workspace.collect, self.work)
        (self.work / "sym.md").unlink()
        os.link(self.work / "read.md", self.work / "hard.md")
        self.assertRaises(Fault, workspace.collect, self.work)
        (self.work / "hard.md").unlink()
        bad = self.save()
        bad["snapshot"]["files"].append(dict(path="Read.md", **rules.blob(b"case")))
        self.assertRaises(Fault, self.store.checkpoint, bad)
        bad = self.save()
        bad["snapshot"]["files"].append(
            dict(path="allowed.py", **rules.blob(b"api_key = 'secret-token'"))
        )
        self.assertRaises(Fault, self.store.checkpoint, bad)
        self.assertIsNone(self.store.head())
        with patch.object(workspace, "OUTPUT", self.work):
            (self.work / "a.txt").symlink_to(self.work / "read.md")
            self.assertRaises(Fault, workspace.capture, "../a.txt")
            self.assertRaises(OSError, workspace.capture, "a.txt")
            (self.work / "a.txt").unlink()
            (self.work / "a.txt").write_text("Content")
            captured = workspace.capture("a.txt")
            self.assertEqual(captured, rules.blob(b"Content"))
        with patch.object(workspace, "INPUT", self.work):
            path = Path(workspace.materialize(dict(captured, filename="../../.env"))["path"])
            self.assertTrue(path.is_relative_to(self.work))
            self.assertEqual(path.read_bytes(), b"Content")
            self.assertRaises(
                Fault, workspace.materialize, dict(captured, size=20, filename="test.md")
            )


if __name__ == "__main__":
    unittest.main()
