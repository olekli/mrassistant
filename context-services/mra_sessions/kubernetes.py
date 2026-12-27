"""Small Kubernetes client for a namespace-scoped, pinned pod template only."""

from __future__ import annotations

import contextlib
import os
import http.client
import ssl
import time
from pathlib import Path
from urllib.parse import urlencode

from . import pod
from .common import Fault, decode, encode, new_id, require, uid

APISERVER = "kubernetes.default.svc"
SERVICE = Path("/var/run/secrets/kubernetes.io/serviceaccount")
MIB = 1024 * 1024


def auth():
    return "Bearer " + (SERVICE / "token").read_text().strip()


def collection(workspace):
    return "/api/v1/namespaces/" + pod.namespace(workspace) + "/pods"


def resource(record):
    return collection(record["workspace"]) + "/" + pod.name(record["lease"])


def command(provider, operation):
    require(operation in ("csr", "install", "status", "attach", "checkpoint"))
    interpreter = {"codex": "/usr/bin/python3", "vibe": "/usr/local/bin/python3"}[provider]
    return [interpreter, "-IBu", "/opt/session/start.py", operation]


class Client:
    def __init__(self):
        self.ca = SERVICE / "ca.crt"

    def request(self, verb, path, value=None):
        conn = http.client.HTTPSConnection(
            APISERVER, 443, timeout=5, context=ssl.create_default_context(cafile=str(self.ca))
        )
        try:
            headers = {
                "Authorization": auth(),
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
            conn.request(verb, path, None if value is None else encode(value), headers)
            reply = conn.getresponse()
            raw = reply.read(2 * MIB + 1)
            if reply.status == 404 and verb in ("GET", "DELETE"):
                return None
            if reply.status in (403, 409, 422):
                event_code = {403: "denied", 409: "conflict", 422: "invalid"}[reply.status]
                raise Fault(event_code)
            require(reply.status in (200, 201, 202) and len(raw) <= 2 * MIB, "unavailable")
            return decode(raw)
        finally:
            conn.close()


class Cluster(Client):
    def __init__(self, cfg):
        super().__init__()
        self.cfg = pod.validate(cfg)

    def pressure(self):
        try:
            item = self.request("GET", "/api/v1/nodes/" + self.cfg["node"])
            return any(
                c["type"] in ("DiskPressure", "MemoryPressure", "PIDPressure")
                and c["status"] == "True"
                for c in item["status"]["conditions"]
            )
        except (Fault, KeyError, OSError, TypeError):
            # Unknown pressure cannot justify stopping a session.
            return False

    def storage(self, entry):
        workspace = uid(entry["workspace"])
        root = "/api/v1/namespaces/" + pod.namespace(workspace)
        ns = self.request("GET", root)
        require(
            ns
            and ns["metadata"]["uid"] == entry["namespace"]
            and ns["metadata"]["labels"].get("mrassistant.io/workspace") == workspace
            and not ns["metadata"].get("deletionTimestamp"),
            "quarantine",
        )
        found = {}
        for name, expected in entry["claims"].items():
            require(name in ("codex-history", "vibe-history", "workspace"))
            item = self.request("GET", root + "/persistentvolumeclaims/" + name)
            require(
                item
                and item["metadata"]["uid"] == expected["uid"]
                and not item["metadata"].get("deletionTimestamp"),
                "quarantine",
            )
            spec = item["spec"]
            phase = item.get("status", {}).get("phase", "Pending")
            volume = spec.get("volumeName")
            require(
                spec["storageClassName"] == os.environ.get("MRA_STORAGE_CLASS","mrassistant-retained")
                and spec["accessModes"] == ["ReadWriteOnce"]
                and spec.get("volumeMode", "Filesystem") == "Filesystem"
                and spec["resources"]["requests"]["storage"]
                == ("2Gi" if name == "workspace" else "1Gi")
                and phase in ("Pending", "Bound")
                and (phase != "Bound" or volume)
                and (not expected["volume"] or expected["volume"] == volume),
                "quarantine",
            )
            if volume and not expected["volume"]:
                found[name] = volume
        return found

    def dry_run(self, workspace, provider):
        row = dict(workspace=workspace, provider=provider, lease=new_id())
        item = self.request(
            "POST", collection(workspace) + "?dryRun=All", pod.template(self.cfg, row)
        )
        # Some API servers omit the UID for non-persistent creates.
        item["metadata"].setdefault("uid", new_id())
        pod.check(self.cfg, row, item)

    def pods(self, workspace):
        require(workspace in self.cfg["workspaces"], "denied")
        result = self.request("GET", collection(workspace) + "?limit=8")
        require(result is not None and not result["metadata"].get("continue"), "quarantine")
        return result["items"]

    def current(self, record):
        item = self.request("GET", resource(record))
        require(
            item
            and not item["metadata"].get("deletionTimestamp")
            and item["status"]["phase"] == "Running",
            "unavailable",
        )
        require(pod.check(self.cfg, record, item) == record["pod"], "revoked")
        return item

    def create(self, record):
        item = self.request("POST", collection(record["workspace"]), pod.template(self.cfg, record))
        return pod.check(self.cfg, record, item)

    def remove(self, record, identified):
        expected = uid(record["pod"])
        require(pod.check(self.cfg, record, identified) == expected, "quarantine")
        self.request(
            "DELETE",
            resource(record),
            {
                "apiVersion": "v1",
                "kind": "DeleteOptions",
                "preconditions": {"uid": expected},
                "propagationPolicy": "Foreground",
            },
        )

    @contextlib.contextmanager
    def connect(self, record, op):
        import websocket

        self.current(record)
        params = urlencode(
            dict(
                container="terminal",
                stdout="true",
                stderr="true",
                stdin="true" if op in ("attach", "install") else "false",
                tty="false",
                command=command(record["provider"], op),
            ),
            doseq=True,
        )
        client = websocket.create_connection(
            "wss://" + APISERVER + resource(record) + "/exec?" + params,
            timeout=6,
            header=["Authorization: " + auth()],
            suppress_origin=True,
            subprotocols=["v4.channel.k8s.io"],
            sslopt={
                "ca_certs": str(self.ca),
                "cert_reqs": ssl.CERT_REQUIRED,
                "check_hostname": True,
            },
            enable_multithread=True,
        )
        try:
            require(client.getsubprotocol() == "v4.channel.k8s.io", "version_unsupported")
            yield client
        finally:
            client.shutdown()

    def call(self, record, op, payload=None):
        require(
            op in ("csr", "install", "status", "checkpoint")
            and (payload is None) == (op != "install")
        )
        end = time.monotonic() + 10
        with self.connect(record, op) as stream:
            if payload is not None:
                stream.send_binary(b"\0" + encode(payload) + b"\n")
            result = bytearray()
            while time.monotonic() < end:
                data = stream.recv()
                require(isinstance(data, bytes) and data and len(data) <= 16384, "unavailable")
                if data[0] == 3:
                    require(decode(data[1:])["status"] == "Success", "unavailable")
                    return bytes(result)
                if data[0] == 1:
                    result.extend(data[1:])
                    require(len(result) <= 16384, "too_large")
                else:
                    require(data[0] == 2, "invalid")
        raise Fault("unavailable")
