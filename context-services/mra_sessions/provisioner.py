"""Reconcile immutable workspace resources. No deletion, patching or shell API."""

from __future__ import annotations

import copy
import re
import time
from pathlib import Path

from . import pod
from .common import Fault, Remote, decode, event, fields, require, uid
from .kubernetes import Client

CONFIG = Path("/run/policy/provisioner.json")
LABEL = "mrassistant.io/workspace"
MANAGED = "mrassistant.io/managed"
STORAGE = "mrassistant-retained"
ROOT = "/api/v1/namespaces"
NET = "/apis/networking.k8s.io/v1/namespaces"
RBAC = "/apis/rbac.authorization.k8s.io/v1/namespaces"
# Both the API paths and names are closed sets. Grant manager access last.
RESOURCES = {
    "namespace": (ROOT, "", "Namespace", ""),
    "isolation": (NET, "networkpolicies", "NetworkPolicy", "isolation"),
    "quota": (ROOT, "resourcequotas", "ResourceQuota", "one-writer"),
    "account": (ROOT, "serviceaccounts", "ServiceAccount", "workspace"),
    "codex": (NET, "networkpolicies", "NetworkPolicy", "codex"),
    "vibe": (NET, "networkpolicies", "NetworkPolicy", "vibe"),
    **{
        key: (ROOT, "persistentvolumeclaims", "PersistentVolumeClaim", key)
        for key in ("workspace", "codex-history", "vibe-history")
    },
    "observer": (RBAC, "rolebindings", "RoleBinding", "session-observer"),
    "manager": (RBAC, "rolebindings", "RoleBinding", "session-manager"),
}


def render(template, workspace):
    """Use the same reviewed resource shapes as installation and admission."""
    ns = pod.namespace(workspace)
    require(set(template) == RESOURCES.keys())
    for key, (root, path, kind, expected) in RESOURCES.items():
        spec = copy.deepcopy(template[key])
        meta = spec["metadata"]
        require(spec["kind"] == kind and not meta.get("namespace"))
        if path:
            meta["namespace"] = ns
            require(meta["name"] == expected)
            root += "/" + ns + "/" + path
        else:
            meta["name"] = ns
        meta.setdefault("labels", {}).update({LABEL: workspace, MANAGED: "session"})
        yield key, root, spec


def inspect(spec, actual, previous):
    meta = actual["metadata"]
    identity = uid(meta["uid"])
    require(
        not meta.get("deletionTimestamp")
        and not meta.get("ownerReferences")
        and all(meta.get(k) == v for k, v in spec["metadata"].items() if k != "labels")
        and all(meta.get("labels", {}).get(k) == v for k, v in spec["metadata"]["labels"].items())
        and actual["kind"] == spec["kind"]
        and actual["apiVersion"] == spec["apiVersion"],
        "quarantine",
    )
    if previous:
        require(previous["identity"] == identity, "quarantine")
    volume = None
    kind = spec["kind"]
    if kind == "PersistentVolumeClaim":
        observed = dict(actual["spec"])
        volume = observed.pop("volumeName", None)
        require(
            observed.pop("volumeMode", "Filesystem") == "Filesystem"
            and observed == spec["spec"]
            and actual.get("status", {}).get("phase", "Pending") in ("Pending", "Bound"),
            "quarantine",
        )
        require(not (previous or {}).get("volume") or previous["volume"] == volume, "quarantine")
        require(not volume or re.fullmatch(r"[a-z0-9.-]{1,253}", volume), "quarantine")
        require(actual.get("status", {}).get("phase") != "Bound" or volume, "quarantine")
    elif kind == "Namespace":
        require(actual.get("status", {}).get("phase") == "Active", "busy")
    elif kind == "ServiceAccount":
        require(
            actual.get("automountServiceAccountToken") is False
            and not actual.get("secrets")
            and not actual.get("imagePullSecrets"),
            "quarantine",
        )
    elif kind == "RoleBinding":
        require(
            actual["roleRef"] == spec["roleRef"] and actual["subjects"] == spec["subjects"],
            "quarantine",
        )
    else:
        expected = spec["spec"]
        if kind == "NetworkPolicy":
            expected = {k: v for k, v in expected.items() if v != []}
        require(actual["spec"] == expected, "quarantine")
    return dict(identity=identity, volume=volume)


class Provisioner:
    def __init__(self, config, api=None, remote=None):
        fields(config, ("template", "node", "resources"))
        require(
            config["template"] == 1 and re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,62}", config["node"])
        )
        self.config = config
        self.api = api or Client()
        self.remote = remote or Remote(timeout=6)
        self.last_created = -60

    def send(self, action, **args):
        return self.remote.post("/internal/provision", dict(action=action, **args))

    def apply(self, claim, known):
        workspace = uid(claim["workspace"])
        require(claim["template"] == self.config["template"], "version_unsupported")
        renew = time.monotonic() + 15
        for key, root, spec in render(self.config["resources"], workspace):
            if time.monotonic() >= renew:
                self.send("renew", claim=claim)
                renew = time.monotonic() + 15
            path = root + "/" + spec["metadata"]["name"]
            actual = self.api.request("GET", path)
            if actual is None:
                # The acknowledged UID is a permanent tombstone as well as a
                # receipt. Never replace a missing claim with an empty one.
                require(key not in known, "quarantine")
                if key == "namespace":
                    require(not known, "quarantine")
                    node = self.api.request("GET", "/api/v1/nodes/" + self.config["node"])
                    conditions = {
                        item["type"]: item["status"] for item in node["status"]["conditions"]
                    }
                    require(
                        conditions.get("Ready") == "True"
                        and conditions.get("DiskPressure") == "False",
                        "storage_limit",
                    )
                    require(time.monotonic() - self.last_created >= 4, "busy")
                    self.last_created = time.monotonic()
                # Revalidate expiry and revision immediately before each create.
                self.send("renew", claim=claim)
                try:
                    self.api.request("POST", root, spec)
                except Fault as problem:
                    if problem.reason != "conflict":
                        raise
                actual = self.api.request("GET", path)
                require(actual is not None, "unavailable")
            observed = inspect(spec, actual, known.get(key))
            if known.get(key) != observed:
                self.send("observed", claim=claim, evidence=dict(resource=key, **observed))
        self.send("complete", claim=claim)

    def step(self):
        item = self.send("claim")
        if not item:
            return False
        fields(item, ("claim", "observed", "expires"))
        claim = fields(item["claim"], ("workspace", "revision", "template", "attempt"))
        uid(claim["attempt"])
        try:
            self.apply(claim, item["observed"])
        except Exception as error:
            reason = error.reason if isinstance(error, Fault) else "unavailable"
            self.send("failed", claim=claim, reason=reason)
            event("provision_" + reason)
        return True


def serve():
    worker = Provisioner(decode(CONFIG.read_bytes()))
    while True:
        try:
            time.sleep(4 if worker.step() else 3)
        except Exception:
            event("provision_unavailable")
            time.sleep(10)
