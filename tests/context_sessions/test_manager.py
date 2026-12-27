"""Faults at the state/manager boundary, with no cluster, network or credentials."""

import socket
import struct
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "context-services"))
from mra_sessions import manager, pod
from mra_sessions.common import Fault, new_id
from mra_sessions.kubernetes import command


class Reconciliation(unittest.TestCase):
    def setUp(self):
        self.workspace = new_id()
        self.epoch = new_id()
        self.row = dict(
            lease=new_id(),
            generation=new_id(),
            provider="codex",
            workspace=self.workspace,
            pod=None,
            epoch=None,
            state="starting",
        )
        self.config = {
            "version": 1,
            "images": {"codex": "a@sha256:" + "a" * 64, "vibe": "b@sha256:" + "b" * 64},
            "workspaces": {self.workspace: ["codex", "vibe"]},
        }
        self.api = Mock()
        self.api.pods.return_value = []
        self.remote = Mock()
        self.owner = Mock(return_value=dict(epoch=self.epoch))
        self.manager = manager.Manager(self.config, self.api, self.remote, self.owner)
        self.addCleanup(self.manager.executor.shutdown)
        silent = patch.object(manager, "event")
        self.events = silent.start()
        self.addCleanup(silent.stop)

    def running(self):
        self.row.update(state="running", epoch=self.epoch, pod=new_id())
        obj = pod.template(self.config, self.row)
        obj["metadata"]["uid"] = self.row["pod"]
        obj["status"] = {"phase": "Running"}
        self.api.pods.return_value = [obj]
        return obj

    def advance(self):
        self.manager.reconcile(self.workspace, self.row)

    def operations(self):
        return [call.args[1] for call in self.remote.post.call_args_list]

    def test_create_reply_lost_reuses_original_uid(self):
        obj = pod.template(self.config, self.row)
        obj["metadata"]["uid"] = new_id()
        obj["status"] = {"phase": "Pending"}
        self.api.create.side_effect = TimeoutError()
        self.advance()
        self.assertEqual(self.operations(), [])
        self.api.pods.return_value = [obj]
        self.advance()
        self.assertEqual(
            self.operations(),
            [
                dict(
                    action="bind",
                    lease=self.row["lease"],
                    pod=obj["metadata"]["uid"],
                    epoch=self.epoch,
                ),
                # The recovered Pod is still pending. Renew the same lease
                # without issuing a credential or accepting an attachment.
                dict(
                    action="heartbeat",
                    claim=dict(
                        lease=self.row["lease"],
                        generation=self.row["generation"],
                        pod=obj["metadata"]["uid"],
                    ),
                    ready=False,
                    epoch=self.epoch,
                ),
            ],
        )
        self.assertEqual(self.api.create.call_count, 1)
        self.api.call.assert_not_called()
        self.api.remove.assert_not_called()

    def test_account_replacement_never_installs_a_new_identity(self):
        self.running()
        self.owner.return_value = dict(epoch=new_id())
        self.advance()
        self.assertEqual(
            self.operations(),
            [dict(action="drain", lease=self.row["lease"], reason="sign_in_required")],
        )
        self.api.call.assert_not_called()
        self.api.remove.assert_not_called()

    def test_draining_waits_for_observed_deletion_even_after_restart(self):
        obj = self.running()
        self.row["state"] = "draining"
        self.advance()
        self.api.remove.assert_called_once_with(self.row, obj)
        obj["metadata"]["deletionTimestamp"] = "now"
        self.advance()
        self.assertEqual(self.operations(), [])
        self.api.pods.return_value = []
        self.advance()
        self.assertEqual(
            self.operations(), [dict(action="closed", lease=self.row["lease"], pod=self.row["pod"])]
        )
        self.owner.assert_not_called()

    def test_never_attach_or_delete_an_unrecognized_pod(self):
        for fault in ("uid", "image", "mount", "env", "extra"):
            with self.subTest(fault=fault):
                obj = self.running()
                container = obj["spec"]["containers"][0]
                if fault == "uid":
                    obj["metadata"]["uid"] = new_id()
                elif fault == "image":
                    container["image"] = self.config["images"]["vibe"]
                elif fault == "mount":
                    obj["spec"]["volumes"][0]["persistentVolumeClaim"]["claimName"] = "another"
                elif fault == "env":
                    container["env"] = [dict(name="NEW", value="value")]
                else:
                    self.api.pods.return_value.append(obj)
                self.advance()
                self.assertEqual(self.operations()[-1]["reason"], "quarantine")
                self.row.update(state="draining")
                self.advance()
        self.api.call.assert_not_called()
        self.api.remove.assert_not_called()

    def test_manager_restart_renews_certificate_without_starting_another_pod(self):
        self.running()
        self.api.call.side_effect = [b"csr", b"ok", b'{"ready":true}', b"ok"]
        self.row["checkpoint"] = True
        with patch.object(manager, "workload_cert", return_value=b"cert") as sign, patch.object(
            Path, "read_text", return_value="root"
        ):
            self.advance()
            self.advance()
        sign.assert_called_once_with(manager.SIGNER, "csr", manager.claim(self.row))
        self.api.create.assert_not_called()
        self.assertEqual(
            [call.args[1] for call in self.api.call.call_args_list],
            ["csr", "install", "status", "checkpoint"],
        )
        self.assertEqual([op["action"] for op in self.operations()], ["heartbeat"] * 3)

    def test_unreachable_owner_drains_on_timeout(self):
        self.running()
        self.owner.side_effect = TimeoutError()
        self.advance()
        self.assertEqual(self.operations(), [])
        self.manager.error_since[self.workspace] = time.monotonic() - 22
        self.advance()
        self.assertEqual(self.operations()[0]["reason"], "unavailable")
        self.api.call.assert_not_called()

    def test_one_concurrent_reconcile_per_workspace(self):
        self.remote.post.return_value = {"sessions": [self.row]}
        started = threading.Event()
        end = threading.Event()

        def hold(workspace, row):
            started.set()
            end.wait(3)

        with patch.object(self.manager, "reconcile", side_effect=hold) as run:
            self.manager.cycle()
            self.assertTrue(started.wait(1))
            self.manager.cycle()
            end.set()
            self.manager.pending[self.workspace].result(2)
            run.assert_called_once()

    def test_takeover_disconnects_only_old_handle(self):
        old, other = new_id(), new_id()
        streams = [Mock(), Mock()]
        self.manager.streams = {self.row["lease"]: (old, streams[0]), new_id(): (other, streams[1])}
        self.manager.disconnect(self.row["lease"], old)
        streams[0].shutdown.assert_not_called()
        self.manager.disconnect(self.row["lease"], other)
        streams[0].shutdown.assert_called_once_with(socket.SHUT_RDWR)
        streams[1].shutdown.assert_not_called()

    def test_pty_frames_and_fixed_commands(self):
        self.assertRaises(Fault, command, "codex", "exec")
        self.assertRaises(Fault, command, "vibe", "attach; echo")
        resize = struct.pack("!cIHH", b"R", 4, 24, 90)
        data = struct.pack("!cI", b"I", 3) + b"hey"
        for bad in (
            struct.pack("!cI", b"E", 3),
            struct.pack("!cI", b"I", 65535),
            struct.pack("!cIHH", b"R", 4, 0, 90),
        ):
            sender, receiver = socket.socketpair()
            with sender, receiver:
                sender.sendall(resize + data + bad + data)
                sender.shutdown(socket.SHUT_WR)
                target = Mock()
                done = threading.Event()
                manager.inputs(receiver, target, done)
                self.assertTrue(done.is_set())
                self.assertEqual(
                    [call.args[0] for call in target.send_binary.call_args_list],
                    [b"\0" + resize, b"\0" + data],
                )


if __name__ == "__main__":
    unittest.main()
