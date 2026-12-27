#!/usr/bin/env python3
"""Disposable loopback Kubernetes API, real RBAC, defaulting and CEL. No kubeconfig input."""

import argparse
import contextlib
import copy
import http.client
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "context-services"))
from mra_sessions import pod, provisioner
from mra_sessions.common import new_id


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextlib.contextmanager
def process(root, command):
    with (root / (command[0].name + ".log")).open("wb") as log:
        proc = subprocess.Popen(
            command, stdout=log, stderr=log, cwd=root, env={"HOME": str(root), "PATH": os.defpath}
        )
        try:
            yield
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            if proc.returncode not in (-15, 0):
                print((root / (command[0].name + ".log")).read_text()[-1900:], file=sys.stderr)


@contextlib.contextmanager
def server(root, assets):
    def cert(name, subject, issuer=None):
        cmd = [
            "openssl",
            "req",
            "-new",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-x509",
            "-days",
            "1",
            "-keyout",
            name + ".key",
            "-out",
            name + ".crt",
            "-subj",
            subject,
        ]
        if issuer:
            cmd += ["-CA", issuer + ".crt", "-CAkey", issuer + ".key"]
        if name == "server":
            cmd += ["-addext", "subjectAltName=IP:127.0.0.1"]
        subprocess.run(cmd, check=True, cwd=root, capture_output=True)

    cert("ca", "/CN=mra-offline")
    cert("operator", "/CN=fixture/O=system:masters", "ca")
    cert("server", "/CN=localhost", "ca")
    cert("service", "/CN=fixture-service")
    api = port()
    etcd = f"http://127.0.0.1:{port()}"
    peer = f"http://127.0.0.1:{port()}"
    with (
        process(
            root,
            [
                assets / "etcd",
                "--name=fixture",
                "--data-dir=etcd-data",
                "--log-level=error",
                "--listen-client-urls=" + etcd,
                "--advertise-client-urls=" + etcd,
                "--listen-peer-urls=" + peer,
                "--initial-advertise-peer-urls=" + peer,
                "--initial-cluster=fixture=" + peer,
            ],
        ),
        process(
            root,
            [
                assets / "kube-apiserver",
                "--etcd-servers=" + etcd,
                "--bind-address=127.0.0.1",
                "--advertise-address=127.0.0.1",
                f"--secure-port={api}",
                "--service-cluster-ip-range=10.43.0.0/16",
                "--service-account-issuer=https://fixture.invalid",
                "--service-account-key-file=service.crt",
                "--service-account-signing-key-file=service.key",
                "--authorization-mode=RBAC",
                "--anonymous-auth=false",
                "--client-ca-file=ca.crt",
                "--tls-cert-file=server.crt",
                "--tls-private-key-file=server.key",
                "--profiling=false",
            ],
        ),
    ):

        def client(who=None):
            tls = ssl.create_default_context(cafile=str(root / "ca.crt"))
            tls.load_cert_chain(root / "operator.crt", root / "operator.key")

            def request(method, path, value=None, deny=False, expected=None):
                conn = http.client.HTTPSConnection("127.0.0.1", api, context=tls, timeout=8)
                headers = {"Content-Type": "application/json", "Accept": "application/json"}
                if who:
                    headers["Impersonate-User"] = who
                try:
                    conn.request(
                        method,
                        path,
                        body=json.dumps(value) if value is not None else None,
                        headers=headers,
                    )
                    response = conn.getresponse()
                    raw = response.read()
                    if path == "/readyz":
                        return response.status == 200
                    result = json.loads(raw)
                    if deny:
                        assert response.status in (403, 422, 400), (
                            response.status,
                            path,
                            raw[:400],
                        )
                        if expected:
                            assert expected.lower() in result.get("message", "").lower(), (
                                result.get("message")
                            )
                        return None
                    if method == "GET" and response.status == 404:
                        return None
                    assert response.status in (200, 201, 202), (
                        response.status,
                        method,
                        path,
                        result.get("message", "")[-720:],
                    )
                    return result
                finally:
                    conn.close()

            return request

        for _ in range(75):
            with contextlib.suppress(OSError):
                if client()("GET", "/readyz"):
                    break
            time.sleep(0.25)
        else:
            raise TimeoutError("API did not start")
        yield client


def exercise(client, base):
    sys.path.insert(0, str(base))
    import fleet
    import resources as r
    from mra_sessions.kubernetes import Cluster

    cfg = dict(
        version=2,
        node="fixture",
        node_ipv4="203.0.113.8",
        capacity=2,
        images={
            p: p + "@sha256:" + f"{k}" * 64 for k, p in enumerate(("codex", "vibe", "control"))
        },
        owners={p: p + "@sha256:" + f"{k}" * 64 for k, p in enumerate(("codex", "vibe"))},
        installation=dict(automatic=True, paused=False),
    )
    fleet.validate(cfg)
    admin = client()
    provision = client(fleet.ACTOR)
    manager = client(fleet.MANAGER)
    guards = "/apis/admissionregistration.k8s.io/v1/"
    role = "/apis/rbac.authorization.k8s.io/v1/"
    ns = "/api/v1/namespaces"
    admin("POST", ns, r.namespace(r.CONTROL))
    admin("POST", ns, r.namespace("unrelated"))
    node = admin("POST", "/api/v1/nodes", r.resource("Node", None, "fixture"))
    node["status"] = {
        "conditions": [
            dict(type=k, status=v) for k, v in (("Ready", "True"), ("DiskPressure", "False"))
        ]
    }
    admin("PUT", "/api/v1/nodes/fixture/status", node)
    policies = fleet.admission(cfg)
    for obj in policies:
        admin(
            "POST",
            guards
            + (
                "validatingadmissionpolicies"
                if obj["kind"] == "ValidatingAdmissionPolicy"
                else "validatingadmissionpolicybindings"
            ),
            obj,
        )
    for obj in fleet.rbac(cfg):
        kind = obj["kind"]
        admin(
            "POST",
            role + kind.lower() + "s"
            if kind != "ServiceAccount"
            else ns + "/" + r.CONTROL + "/serviceaccounts",
            obj,
        )
    time.sleep(2)
    for obj in policies[::2]:
        check = admin("GET", guards + "validatingadmissionpolicies/" + obj["metadata"]["name"])
        if check.get("status", {}).get("typeChecking", {}).get("expressionWarnings"):
            print(obj["metadata"]["name"], check["status"]["typeChecking"]["expressionWarnings"])
    provision("POST", ns, r.namespace("other"), deny=True)
    provision("POST", ns + "/unrelated/pods", {}, deny=True)
    provision("GET", ns + "/unrelated/secrets/credentials", deny=True)
    provision(
        "POST",
        ns + "/unrelated/serviceaccounts",
        r.resource("ServiceAccount", "unrelated", "workspace"),
        deny=True,
    )
    provision("POST", role + "clusterrolebindings", {}, deny=True)
    worker = provisioner.Provisioner(fleet.workspace_template(cfg))

    class API:
        @staticmethod
        def request(method, path, value=None):
            item = provision(method, path, value)
            if method == "POST" and item["kind"] == "ResourceQuota":
                # Envtest has no controller manager. Simulate the controller
                # initializing the quota that the real admission plugin reads.
                item["status"] = dict(
                    hard=item["spec"]["hard"], used={k: "0" for k in item["spec"]["hard"]}
                )
                admin("PUT", path + "/one-writer/status", item)
            return item

    worker.api = API()
    inventories = {}

    def report(action, claim, **kwargs):
        if action == "observed":
            e = kwargs["evidence"]
            inventories[claim["workspace"]][e["resource"]] = {
                k: e[k] for k in ("identity", "volume")
            }

    worker.send = report
    ids = [new_id(), new_id()]
    for workspace in ids:
        inventories[workspace] = {}
        claim = dict(workspace=workspace, revision=1, template=1, attempt=new_id())
        worker.last_created = -60
        worker.apply(claim, {})
        worker.apply(claim, inventories[workspace])
        assert len(inventories[workspace]) == 11
        prefix = ns + "/" + pod.namespace(workspace)
        provision("DELETE", prefix, deny=True)
        provision("GET", prefix + "/secrets", deny=True)
        provision("POST", prefix + "/pods", {}, deny=True)
        manager("POST", prefix + "/persistentvolumeclaims", {}, deny=True)
        namespace = admin("GET", prefix)
        namespace["metadata"]["labels"][provisioner.LABEL] = new_id()
        admin("PUT", prefix, namespace, deny=True)
        for key, path, spec in provisioner.render(worker.config["resources"], workspace):
            bad = copy.deepcopy(spec)
            if key == "namespace":
                bad["metadata"]["name"] = pod.namespace(new_id())
            elif key == "manager":
                bad["subjects"][0]["name"] = "provisioner"
            elif key == "observer":
                bad["roleRef"]["name"] = "cluster-admin"
            elif key == "account":
                bad["automountServiceAccountToken"] = True
            elif key == "quota":
                bad["spec"]["hard"]["pods"] = "3"
            elif key in ("isolation", "codex", "vibe"):
                bad["spec"]["egress"] = [{}]
            else:
                bad["spec"]["storageClassName"] = "other"
            # Names are already occupied. A real admission denial (403/422)
            # must come before the storage conflict (409).
            provision("POST", path + "?dryRun=All", bad, deny=True)
    print("Passed two independent namespace reconciliations, real CEL and provisioner RBAC")
    config = dict(
        version=2,
        images={k: cfg["images"][k] for k in ("codex", "vibe")},
        node="fixture",
        workspaces={w: ["codex", "vibe"] for w in ids},
    )
    cluster = Cluster(config)
    cluster.request = manager
    for workspace in ids:
        prefix = ns + "/" + pod.namespace(workspace)
        inventory = inventories[workspace]
        entry = dict(
            workspace=workspace,
            namespace=inventory["namespace"]["identity"],
            claims={
                key: dict(uid=inventory[key]["identity"], volume=None)
                for key in ("workspace", "codex-history", "vibe-history")
            },
        )
        assert cluster.storage(entry) == {}
        for provider in ("codex", "vibe"):
            cluster.dry_run(workspace, provider)
            record = dict(workspace=workspace, provider=provider, lease=new_id())
            for key in ("deadline", "command", "image", "mount", "container", "token", "env"):
                obj = pod.template(config, record)
                spec = obj["spec"]
                main = spec["containers"][0]
                if key == "deadline":
                    spec["activeDeadlineSeconds"] = 28800
                elif key == "command":
                    main["command"] = ["echo"]
                elif key == "image":
                    main["image"] = "other"
                elif key == "mount":
                    spec["volumes"][0]["persistentVolumeClaim"]["claimName"] = "unknown"
                elif key == "container":
                    spec["containers"].append(dict(main, name="sidecar"))
                elif key == "token":
                    spec["automountServiceAccountToken"] = True
                else:
                    main["env"] = [dict(name="EXTRA", value="bad")]
                manager("POST", prefix + "/pods?dryRun=All", obj, deny=True)
        manager("POST", ns + "/unrelated/pods", {}, deny=True)
    print(
        "Passed manager storage and both Pod templates, including rejection of injected deadlines"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--assets", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mra-api-") as directory:
        with server(Path(directory), args.assets.resolve()) as client:
            exercise(client, ROOT / "deploy/base/sessions")
