import concurrent.futures
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "context-services"))
from mra_sessions.common import Fault, decode, encode, new_id
from mra_sessions.identity import Peer
from mra_sessions.owner import Owner, activate, confirm_identity, lock
from mra_sessions.providers import Codex, Credential


class FirstLogin(unittest.TestCase):
    def test_operator_prompt_needs_a_deliberate_confirmation(self):
        with patch("builtins.input", side_effect=["", "  ", "APPROVE"]) as prompt:
            confirm_identity()
            self.assertEqual(prompt.call_count, 3)
        for value in ("CANCEL", "approve", "Y", EOFError()):
            with patch("builtins.input", side_effect=["", value]), self.assertRaises(Fault):
                confirm_identity()

    def test_codex_prepares_owner_directory_before_login(self):
        with tempfile.TemporaryDirectory() as tmp, patch("subprocess.run") as run:
            owner = Codex(Path(tmp))
            self.assertFalse(owner.home.exists())

            def start(argv, **kwargs):
                self.assertEqual(argv[:3], ["codex", "login", "--device-auth"])
                self.assertEqual(kwargs["env"]["CODEX_HOME"], str(owner.home))
                self.assertTrue(owner.home.is_dir())
                self.assertEqual(owner.home.stat().st_mode & 0o777, 0o700)

            run.side_effect = start
            owner.login()
            owner.login()
            self.assertEqual(run.call_count, 2)
            owner.home.chmod(0o755)
            with self.assertRaises(Fault):
                owner.login()
            owner.home.rmdir()
            owner.home.symlink_to(tmp)
            with self.assertRaises(Fault):
                owner.login()
            self.assertEqual(run.call_count, 2)


class Fake:
    def __init__(self):
        self.counter = 0
        self.mode = ""
        self.binding = dict(provider="codex", account="account", user="fixture")
        self.expiry = 6000
        self.token = "initial"

    def load(self, **kwargs):
        return Credential(self.token, self.expiry, self.binding, "internal-canary-" + self.token)

    def renew(self):
        self.counter += 1
        if self.mode == "lost":
            raise TimeoutError()
        self.token = new_id()
        self.expiry = 9800
        if self.mode == "after":
            raise TimeoutError()
        if self.mode == "crash":
            raise SystemExit()
        if self.mode == "drift":
            self.binding["account"] = "other"


class Issuance(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.client = Fake()
        self.now = 4700
        self.a, self.b = [Peer("workspace", new_id(), new_id(), new_id()) for _ in range(2)]
        self.allowed = {self.a, self.b}
        self.epoch = activate(self.root, self.client, self.client.binding, lambda: self.now)[
            "epoch"
        ]
        self.restart()

    def authorize(self, who, generation=None):
        if who not in self.allowed or generation not in (None, self.epoch):
            raise Fault("revoked")

    def restart(self):
        self.service = Owner(self.root, self.client, self.authorize, lambda: self.now)

    def get(self, peer=None, **extra):
        value = self.service.resolve(
            peer or self.a, dict({"request": new_id(), "minimumValidityMs": 60000}, **extra)
        )
        self.assertNotIn(b"internal-canary", encode(value))
        return value

    def test_operator_renewal_has_no_bearer_and_cannot_replay_ambiguous_exchange(self):
        def renew():
            with lock(self.root / "change.lock"):
                return self.service.verify_renewal(decode(self.service.state.read_bytes()))

        self.get()
        with self.assertRaisesRegex(Fault, "busy"):
            renew()
        self.now += 180
        result = renew()
        self.assertEqual(result, dict(verified=True, last_refresh=self.now, expires=9800))
        self.restart()
        self.get()
        self.assertEqual(self.client.counter, 1)
        self.now += 180
        self.client.mode = "lost"
        for _ in range(2):
            with self.assertRaisesRegex(Fault, "renewal_uncertain"):
                renew()
        self.assertEqual(self.client.counter, 2)

    def test_overlap_stale_and_refusal(self):
        old = self.get()
        with self.assertRaisesRegex(Fault, "denied"):
            self.get(self.b, rejectedRevision=old["revision"])
        self.assertEqual(self.get(self.b), old)
        barrier = threading.Barrier(2)

        def rotate(who):
            barrier.wait(timeout=2)
            return self.get(who, rejectedRevision=old["revision"])

        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            result = list(pool.map(rotate, (self.a, self.b)))
        self.assertEqual(result[0], result[1])
        self.assertNotEqual(result[0]["revision"], old["revision"])
        self.assertEqual(self.client.counter, 1)
        self.restart()
        self.assertEqual(result[0], self.get(rejectedRevision=old["revision"]))
        with self.assertRaisesRegex(Fault, "rejected"):
            self.get(rejectedRevision=result[0]["revision"])
        self.assertEqual(self.client.counter, 1)

    def test_crash(self):
        before = self.get()
        self.client.mode = "crash"
        with self.assertRaises(SystemExit):
            self.get(rejectedRevision=before["revision"])
        self.restart()
        self.assertEqual(self.get()["token"], self.client.token)
        self.assertEqual(self.client.counter, 1)

    def test_after_persist(self):
        self.client.mode = "after"
        self.now = 5999
        self.assertEqual(self.get()["token"], self.client.token)
        self.assertEqual(self.client.counter, 1)

    def test_lost(self):
        self.client.mode = "lost"
        self.now = 5999
        for _ in range(2):
            with self.assertRaisesRegex(Fault, "renewal_uncertain"):
                self.get()
            self.restart()
        self.assertEqual(self.client.counter, 1)
        self.assertIn("attempt", decode((self.root / "state.json").read_bytes()))

    def test_binding(self):
        self.client.mode = "drift"
        self.now = 5999
        with self.assertRaisesRegex(Fault, "renewal_uncertain"):
            self.get()
        self.restart()
        with self.assertRaisesRegex(Fault, "renewal_uncertain"):
            self.get()

    def test_revoke_while_renewing(self):
        original = self.client.renew

        def renew():
            original()
            self.allowed.remove(self.a)

        self.client.renew = renew
        self.now = 5999
        with self.assertRaisesRegex(Fault, "revoked"):
            self.get()
        self.assertEqual(self.get(self.b)["token"], self.client.token)

    def test_no_overrides(self):
        for args in (
            {"provider": "vibe"},
            {"login": "foo"},
            {"minimumValidityMs": True},
            {"minimumValidityMs": 300001},
            {"rejectedRevision": "random"},
        ):
            with self.assertRaises(Fault):
                self.get(**args)
        with lock(self.root / "change.lock"), self.assertRaisesRegex(Fault, "busy"):
            self.get()
        self.assertEqual(self.client.counter, 0)
        self.epoch = new_id()
        with self.assertRaisesRegex(Fault, "revoked"):
            self.get()


if __name__ == "__main__":
    unittest.main()
