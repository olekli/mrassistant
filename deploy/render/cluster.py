"""Kubernetes access is always tied to an explicit context and cluster identity."""

import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import time

from store import Error, need, encode
from render import key


def unwrap(result):
    return result.get("items", []) if result.get("kind") == "List" else [result]


def listing(items):
    return {"apiVersion": "v1", "kind": "List", "items": list(items)}


def ipv4_node(node, address, pod_range):
    ips = {
        row["address"]
        for row in node["status"]["addresses"]
        if row["type"] in ("InternalIP", "ExternalIP")
    }
    need(
        all(ipaddress.ip_address(ip).version == 4 for ip in ips),
        "Use an IPv4-only node. Dual-stack clusters are unsupported.",
    )
    need(
        any(
            row["type"] == "InternalIP" and row["address"] == address
            for row in node["status"]["addresses"]
        ),
        "Node address changed. Follow recovery instructions.",
    )
    spec = node["spec"]
    ranges = set(spec.get("podCIDRs", []))
    if spec.get("podCIDR"):
        ranges.add(spec["podCIDR"])
    need(
        len(ranges) <= 1
        and all(
            ipaddress.ip_network(cidr).version == 4
            and ipaddress.ip_network(cidr).subnet_of(ipaddress.IPv4Network(pod_range))
            for cidr in ranges
        ),
        "Require IPv4-only Pod CIDRs in the configured range",
    )


class Kube:
    def __init__(self, site):
        self.s = site
        c = site["cluster"]
        self.exe = [
            "kubectl",
            "--kubeconfig",
            c["kubeconfig"],
            "--context",
            c["context"],
            "--request-timeout=30s",
        ]
        cfg = Path(c["kubeconfig"])
        need(
            cfg.is_file() and not cfg.stat().st_mode & 0o022,
            "Check kubeconfig path and write permissions",
        )

    def cmd(self, *args, raw=None, timeout=100, quiet=False):
        p = subprocess.run(
            [*self.exe, *args], input=raw or b"", capture_output=True, timeout=timeout
        )
        if p.returncode and not quiet:
            detail = p.stderr.decode(errors="replace")
            code = next(
                (
                    term
                    for term in (
                        "AlreadyExists",
                        "Forbidden",
                        "Conflict",
                        "NotFound",
                        "Invalid",
                        "Unauthorized",
                        "not recognized",
                        "exceeded quota",
                        "timed out",
                        "admission webhook",
                        "certificate",
                        "connection refused",
                    )
                    if term.lower() in detail.lower()
                ),
                "request failed",
            )
            raise Error(
                "Kubernetes "
                + args[0]
                + " "
                + code
                + ". Check the selected operator context, credentials and cluster events."
            )
        return p

    def json(self, *args, data=None):
        output = self.cmd(
            *args, "-o", "json", raw=encode(data) if data is not None else None
        ).stdout
        return json.loads(output) if output.strip() else {}

    def get(self, kind, name, ns=None):
        return self.json(
            "get", kind, name, *(["-n", ns] if ns else []), "--ignore-not-found"
        )

    def identity(self):
        uid = self.get("namespace", "kube-system").get("metadata", {}).get("uid")
        need(uid, "Unable to verify cluster UID")
        return uid

    def operator(self):
        name = self.json("auth", "whoami")["status"]["userInfo"]["username"]
        need(
            isinstance(name, str)
            and 0 < len(name) <= 255
            and not name.startswith(("system:serviceaccount:", "system:node:"))
            and name != "system:anonymous",
            "Use a named human cluster operator for recovery, separate from service accounts",
        )
        return name

    def assert_bound(self, site):
        need(
            self.identity() == site.ids["cluster"],
            "Wrong cluster. The kube-system UID differs from the installation record.",
        )

    def lookup(self, desired):
        if not desired:
            return {}
        minimal = [
            dict(
                apiVersion=x["apiVersion"],
                kind=x["kind"],
                metadata={
                    k: v for k, v in x["metadata"].items() if k in ("name", "namespace")
                },
            )
            for x in desired.values()
        ]
        result = self.json(
            "get", "-f", "-", "--ignore-not-found", data=listing(minimal)
        )
        return {key(x): x for x in unwrap(result) if x}

    def write(self, verb, resource, dry=False):
        try:
            return self.json(
                verb, "-f", "-", *(["--dry-run=server"] if dry else []), data=resource
            )
        except Error as e:
            raise Error(key(resource) + " · " + str(e)) from None

    def remove(self, resource, grace=None):
        """One UID-fenced removal. Never discard replacement resources at the same name."""
        v = resource["apiVersion"]
        k = resource["kind"]
        ns = resource["metadata"].get("namespace")
        m = resource["metadata"]
        plural = {
            "NetworkPolicy": "networkpolicies",
            "StorageClass": "storageclasses",
            "ValidatingAdmissionPolicy": "validatingadmissionpolicies",
        }.get(k, k.lower() + "s")
        path = ("/api/" if v == "v1" else "/apis/") + v + "/"
        if ns:
            path += "namespaces/" + ns + "/"
        opts = dict(
            apiVersion="v1", kind="DeleteOptions", preconditions=dict(uid=m["uid"])
        )
        if grace is not None:
            opts["gracePeriodSeconds"] = grace
        self.cmd(
            "delete",
            "--raw",
            path + plural + "/" + m["name"],
            "-f",
            "-",
            raw=encode(opts),
        )
        for _ in range(120):
            item = self.get(k, m["name"], ns)
            if not item:
                return
            need(
                item["metadata"]["uid"] == m["uid"], "Resource replaced during removal"
            )
            time.sleep(1)
        raise Error("Waiting for removal · " + key(resource))

    def rollout(self, resource, seconds=210):
        m = resource["metadata"]
        p = self.cmd(
            "rollout",
            "status",
            "deployment/" + m["name"],
            "-n",
            m["namespace"],
            f"--timeout={seconds}s",
            f"--request-timeout={seconds + 10}s",
            timeout=seconds + 20,
            quiet=True,
        )
        need(
            p.returncode == 0,
            "Deployment "
            + m["name"]
            + " did not become ready. Run doctor before retrying.",
        )

    def check(self, site, verbose=True):
        self.assert_bound(site)
        c = self.s["cluster"]
        n = self.s["node"]
        v = self.json("version")["serverVersion"]
        need(
            int(v["major"]) == 1 and int(re.match("[0-9]+", v["minor"]).group()) >= 33,
            "Require Kubernetes 1.33+ with native sidecars and validating admission policies",
        )
        node = self.get("node", n["name"])
        need(
            node and node["metadata"]["labels"]["kubernetes.io/hostname"] == n["name"],
            "Check the selected node and its hostname label",
        )
        status = node["status"]
        info = status["nodeInfo"]
        need(
            info["operatingSystem"] == "linux"
            and info["architecture"] == site.release.arch,
            "Linux node and release platform differ",
        )
        kernel = re.match(r"(\d+)\.(\d+)", info["kernelVersion"])
        need(
            kernel and tuple(map(int, kernel.groups())) >= (6, 3),
            "Use Linux 6.3+ for idmapped mounts and user namespaces",
        )
        need(
            not node["spec"].get("unschedulable")
            and any(
                d["type"] == "Ready" and d["status"] == "True"
                for d in status["conditions"]
            ),
            "Node not schedulable or not ready",
        )
        need(
            not any(
                d["type"].endswith("Pressure") and d["status"] == "True"
                for d in status["conditions"]
            ),
            "Resource pressure on selected node",
        )
        ipv4_node(node, n["address"], c["podCIDR"])
        api = self.get("service", "kubernetes", "default")
        need(
            api["spec"]["ipFamilies"] == ["IPv4"]
            and ipaddress.IPv4Address(api["spec"]["clusterIP"])
            in ipaddress.ip_network(c["serviceCIDR"]),
            "Require IPv4 Services in the configured range",
        )
        addresses = self.json(
            "get",
            "endpointslices",
            "-n",
            "default",
            "-l",
            "kubernetes.io/service-name=kubernetes",
        )
        need(
            any(
                c["api"] in e["addresses"]
                and c["apiPort"] in [v["port"] for v in group["ports"]]
                for group in addresses["items"]
                for e in group["endpoints"]
            ),
            "Invalid Kubernetes API endpoint",
        )
        dns = self.get("service", "kube-dns", "kube-system")
        need(
            dns
            and dns["spec"]["clusterIP"] == c["dns"]
            and dns["spec"].get("ipFamilies") == ["IPv4"],
            "Check the DNS Service address",
        )
        existing = self.s["profile"] == "existing"
        sc = self.get("storageclass", c["storageClass"])
        if existing or sc:
            need(
                sc
                and sc["reclaimPolicy"] == "Retain"
                and sc["volumeBindingMode"] == "WaitForFirstConsumer",
                "Select an existing, retained WaitForFirstConsumer class",
            )
        if not existing:
            need(
                "k3s" in v["gitVersion"]
                and len(self.json("get", "nodes")["items"]) == 1,
                "Fresh placement requires a dedicated single-node K3s installation",
            )
            need(
                self.get("storageclass", "local-path")["provisioner"]
                == "rancher.io/local-path",
                "Missing K3s local-path provisioner",
            )
            self.local_node(site)
            minimum = (
                sum(x["bytes"] for x in site.release.data["images"].values())
                + 2147483648
            )
            need(
                shutil.disk_usage("/var/lib/rancher/k3s").free >= minimum,
                "Insufficient node disk space. Leave headroom for database, mail and backup staging.",
            )
            need(
                subprocess.check_output(
                    ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                    text=True,
                ).strip()
                == "yes",
                "Synchronize the node clock before issuing tokens",
            )
            fs = subprocess.check_output(
                ["findmnt", "-no", "FSTYPE", "-T", "/var/lib/rancher/k3s"], text=True
            ).strip()
            need(
                fs in ("ext4", "xfs", "btrfs"),
                "Select a native idmap-capable filesystem for K3s",
            )
        self.cmd(
            "get",
            "--raw",
            "/apis/admissionregistration.k8s.io/v1/validatingadmissionpolicies",
        )
        self.cmd(
            "get",
            "--raw",
            "/apis/admissionregistration.k8s.io/v1/validatingadmissionpolicybindings",
        )
        needed = [
            "namespaces",
            "deployments.apps",
            "services",
            "secrets",
            "persistentvolumeclaims",
            "networkpolicies.networking.k8s.io",
        ]
        if site.s["sessions"]["providers"]:
            needed.extend(
                [
                    "validatingadmissionpolicies",
                    "validatingadmissionpolicybindings",
                    "clusterroles",
                    "clusterrolebindings",
                ]
            )
        for res in needed:
            args = (
                ["-n", "mrassistant-state"]
                if res
                in (
                    "deployments.apps",
                    "services",
                    "secrets",
                    "persistentvolumeclaims",
                    "networkpolicies.networking.k8s.io",
                )
                else []
            )
            need(
                self.cmd("auth", "can-i", "create", res, *args, quiet=True).returncode
                == 0,
                "Operator lacks create permission for " + res,
            )
        if verbose:
            print(
                "Cluster",
                site.ids["cluster"],
                v["gitVersion"],
                "· context",
                c["context"],
            )
            print(
                "Node",
                n["name"],
                info["architecture"],
                info["kernelVersion"],
                "· storage",
                c["storageClass"],
            )
            print(
                "Verified control plane, network settings, placement, release signature and templates."
            )
            print(
                "Run probe separately to exercise Pod isolation and a disposable claim."
            )
        return node

    def local_node(self, site, socket=None):
        need(
            platform.system() == "Linux"
            and platform.machine()
            in (
                ["aarch64", "arm64"]
                if site.release.arch == "arm64"
                else ["x86_64", "amd64"]
            ),
            "Import on the target Linux node",
        )
        addrs = json.loads(subprocess.check_output(["ip", "-j", "address"]))
        need(
            self.s["node"]["address"]
            in {a["local"] for n in addrs for a in n["addr_info"]},
            "Run this operation on the selected node",
        )
        if socket is not None:
            need(
                self.s["profile"] == "existing"
                and socket.is_absolute()
                and socket.resolve() == socket
                and socket.is_socket()
                and socket.stat().st_uid == 0
                and not socket.stat().st_mode & 0o002,
                "Use the absolute root-owned containerd socket of the selected existing node",
            )
            node = self.s["node"]["name"]
            info = self.get("node", node)["status"]["nodeInfo"]
            need(
                info.get("containerRuntimeVersion", "").startswith("containerd://2."),
                "This importer requires containerd 2",
            )
            # Verify the local store against the pinned API before writing any image.
            live = self.json(
                "get",
                "pods",
                "-n",
                "kube-system",
                "--field-selector",
                "spec.nodeName=" + node,
            )["items"]
            expected = {
                (p["metadata"]["uid"], p["metadata"]["name"])
                for p in live
                if p["status"]["phase"] == "Running"
            }
            local = json.loads(
                subprocess.check_output(
                    [
                        "crictl",
                        "--runtime-endpoint",
                        "unix://" + str(socket),
                        "pods",
                        "-o",
                        "json",
                    ],
                    timeout=30,
                    stderr=subprocess.DEVNULL,
                )
            )
            observed = {
                (p["metadata"]["uid"], p["metadata"]["name"])
                for p in local["items"]
                if p["metadata"]["namespace"] == "kube-system"
                and p["state"] == "SANDBOX_READY"
            }
            need(
                expected & observed,
                "Local containerd does not have a live kube-system Pod from this cluster on the selected node",
            )
            return
        need(
            self.cmd_local_identity() == site.ids["cluster"],
            "Local K3s store belongs to another cluster",
        )

    def cmd_local_identity(self):
        return subprocess.check_output(
            [
                "k3s",
                "kubectl",
                "--kubeconfig=/etc/rancher/k3s/k3s.yaml",
                "get",
                "ns",
                "kube-system",
                "-o",
                "jsonpath={.metadata.uid}",
            ],
            timeout=30,
            text=True,
            stderr=subprocess.DEVNULL,
        )
