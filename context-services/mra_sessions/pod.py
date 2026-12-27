"""Deterministic runtime template shared by the manager and admission tests."""

import re

from .common import PROVIDERS, fields, require, uid

LABEL = "mrassistant-session"
TEMP = {"input": "48Mi", "output": "48Mi", "scratch": "256Mi", "tmp": "128Mi", "session": "96Mi"}
LIMITS = {"cpu": "2", "memory": "2Gi", "ephemeral-storage": "128Mi"}
REQUESTS = {"cpu": "100m", "memory": "192Mi", "ephemeral-storage": "32Mi"}


def namespace(workspace):
    return "mra-ws-" + uid(workspace).replace("-", "")


def name(lease):
    return "session-" + uid(lease).replace("-", "")


def mounts(provider):
    require(provider in PROVIDERS)
    refs = {"work": "workspace", "history": provider + "-history"}
    storage = [{"name": k, "persistentVolumeClaim": {"claimName": v}} for k, v in refs.items()]
    storage.extend(
        {"name": k, "emptyDir": {"medium": "Memory", "sizeLimit": v}} for k, v in TEMP.items()
    )
    paths = [
        {
            "name": v["name"],
            "mountPath": "/run/session" if v["name"] == "session" else "/" + v["name"],
        }
        for v in storage
    ]
    return storage, paths


def validate(config):
    fields(config, ("version", "images"), ("node", "workspaces"))
    if config["version"] == 2:
        require(re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,62}", config["node"]))
        config.setdefault("workspaces", {})
    else:
        require(config["version"] == 1 and "node" not in config and config.get("workspaces"))
    require(type(config["workspaces"]) is dict and len(config["workspaces"]) <= 32)
    for workspace, providers in config["workspaces"].items():
        uid(workspace)
        require(
            type(providers) is list
            and 1 <= len(providers) <= 2
            and set(providers) <= set(PROVIDERS)
        )
    require(isinstance(config["images"], dict) and bool(config["images"])
            and set(config["images"]) <= set(PROVIDERS))
    require(all(set(v) <= set(config["images"]) for v in config["workspaces"].values()))
    for image in config["images"].values():
        require(re.fullmatch(r"[a-z0-9._:/-]+@sha256:[a-f0-9]{64}", image))
    require(len(set(config["images"].values())) == len(config["images"]))
    return config


def template(cfg, record):
    workspace, provider = record["workspace"], record["provider"]
    require(provider in cfg["workspaces"][workspace], "denied")
    volumes, paths = mounts(provider)
    container = {
        "name": "terminal",
        "image": cfg["images"][provider],
        "imagePullPolicy": "IfNotPresent",
        "args": ["supervise"],
        "workingDir": "/work",
        "terminationMessagePath": "/root/termination-log",
        "terminationMessagePolicy": "File",
        "resources": {"limits": LIMITS, "requests": REQUESTS},
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
        "volumeMounts": paths,
    }
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name(record["lease"]),
            "namespace": namespace(workspace),
            "labels": {"app": LABEL, "provider": provider},
        },
        "spec": {
            **({"nodeSelector":{"kubernetes.io/hostname":cfg["node"]}} if cfg.get("node") else {}),
            "hostUsers": False,
            "enableServiceLinks": False,
            "automountServiceAccountToken": False,
            "serviceAccountName": "workspace",
            "restartPolicy": "Never",
            "terminationGracePeriodSeconds": 12,
            "dnsPolicy": "ClusterFirst",
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": 1004,
                "runAsGroup": 1004,
                "fsGroup": 1004,
                "fsGroupChangePolicy": "OnRootMismatch",
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [container],
            "volumes": volumes,
        },
    }


def check(cfg, record, pod):
    expected = template(cfg, record)
    meta = pod["metadata"]
    require(all(meta.get(k) == v for k, v in expected["metadata"].items()), "quarantine")
    if record.get("pod"):
        require(uid(meta["uid"]) == record["pod"], "quarantine")
    spec = pod["spec"]
    require(
        "activeDeadlineSeconds" not in spec
        and not any(
            spec.get(k)
            for k in (
                "hostIPC",
                "hostNetwork",
                "hostPID",
                "initContainers",
                "ephemeralContainers",
                "shareProcessNamespace",
                "runtimeClassName",
            )
        ),
        "quarantine",
    )

    def includes(actual, required):
        if isinstance(required, dict):
            return isinstance(actual, dict) and all(
                includes(actual.get(k), v) for k, v in required.items()
            )
        if isinstance(required, list):
            return (
                isinstance(actual, list)
                and len(actual) == len(required)
                and all(includes(a, b) for a, b in zip(actual, required))
            )
        return type(actual) is type(required) and actual == required

    require(includes(spec, expected["spec"]), "quarantine")
    app = spec["containers"][0]
    require(
        not any(app.get(k) for k in ("command", "env", "envFrom", "lifecycle", "stdin", "tty"))
        and not app["securityContext"].get("privileged"),
        "quarantine",
    )
    return uid(meta["uid"])
