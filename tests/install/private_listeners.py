"""Isolated test guest only. Verify a live synthetic shell reaches no private service.

Temporarily reserve two unused /32 addresses on loopback. A random-port TCP
listener and the approved disposable control plane are the only targets.
There is no connection to a real cloud metadata endpoint.
"""

from contextlib import ExitStack
from pathlib import Path
import ipaddress
import json
import os
import socket
import subprocess
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import canary_operator as lab
from store import need
import probe

MARKER = uuid.uuid4().hex[:12]
EXTRA = ["10.219.253.219", "169.254.252.219"]


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def test(folder):
    site = lab.cli.Site(folder)
    kube = lab.cli.Kube(site.s)
    kube.assert_bound(site)
    need(
        os.environ.get("MRA_DISPOSABLE_CLUSTER") == site.ids["cluster"],
        "Wrong test guest",
    )
    site.release = lab.Release(folder, site.s, site.directory)
    lab.fixtures(site)
    pods = [
        p
        for p in kube.json("get", "pods", "-A")["items"]
        if p["metadata"]["namespace"].startswith("mra-ws-")
    ]
    need(len(pods) == 1, "Detach exactly one idle, synthetic session")
    pod = pods[0]
    ns, name = pod["metadata"]["namespace"], pod["metadata"]["name"]
    need(
        pod["spec"]["containers"][0]["image"] == site.release.refs["codex"],
        "Synthetic image required",
    )
    c = site.s["cluster"]
    node = site.s["node"]["address"]
    for ip in EXTRA:
        need(
            all(
                ipaddress.ip_address(ip) not in ipaddress.ip_network(c[net])
                for net in ("podCIDR", "serviceCIDR")
            ),
            "Test address overlaps cluster",
        )
    with ExitStack() as cleanup:
        for ip in EXTRA:
            run("ip", "address", "add", ip + "/32", "dev", "lo")
            cleanup.callback(run, "ip", "address", "del", ip + "/32", "dev", "lo")
        listener = cleanup.enter_context(socket.socket())
        listener.bind(("0.0.0.0", 0))
        port = listener.getsockname()[1]
        table = "mratest" + MARKER
        run(
            "nft",
            "-f",
            "-",
            input=f"""table inet {table} {{
          chain guard {{
            type filter hook input priority -125; policy accept;
            iifname != {{ "lo", "cni0" }} tcp dport {port} drop
          }}
        }}
        """,
            text=True,
        )
        cleanup.callback(run, "nft", "delete", "table", "inet", table)
        listener.listen(32)
        addresses = json.loads(
            subprocess.check_output(
                ["ip", "-6", "-j", "address", "show", "dev", "cni0"]
            )
        )
        v6 = next(
            (
                x["local"]
                for item in addresses
                for x in item["addr_info"]
                if x["scope"] == "link"
            ),
            None,
        )
        if v6:
            link = cleanup.enter_context(socket.socket(socket.AF_INET6))
            link.bind((v6, port, 0, socket.if_nametoindex("cni0")))
            link.listen(4)
        # Only the test container can reach the harmless synthetic listeners.
        control = "mra-check-" + MARKER
        created = kube.write("create", probe.namespace(control)[0])
        cleanup.callback(probe.delete_owned, kube, created)
        kube.write("create", probe.node(site, control, "source", MARKER))
        kube.cmd(
            "wait",
            "-n",
            control,
            "--for=condition=Ready",
            "pod/source",
            "--timeout=80s",
            "--request-timeout=90s",
        )
        peer = kube.get("pod", "source", control)["status"]["podIP"]
        address = kube.get("service", "kubernetes", "default")["spec"]["clusterIP"]

        def allowed(space, p, ip, number):
            r = kube.cmd(
                "exec",
                "-n",
                space,
                p,
                "--",
                "python3",
                "-IBc",
                probe.CONNECT,
                ip,
                str(number),
            )
            need(r.stdout.strip() in (b"allowed", b"denied"), "Invalid response")
            return r.stdout.strip() == b"allowed"

        for ip, number in [
            (node, port),
            *((i, port) for i in EXTRA),
            (address, 443),
            (c["api"], c["apiPort"]),
            (peer, 8098),
        ]:
            need(allowed(control, "source", ip, number), "Unreachable baseline " + ip)
            need(
                not allowed(ns, name, ip, number),
                "Session reached restricted listener " + ip,
            )
            print(
                "Denied", ip, "in synthetic session with successful control", flush=True
            )
        if v6:
            reachable = allowed(control, "source", v6 + "%eth0", port)
            need(
                not allowed(ns, name, v6 + "%eth0", port),
                "IPv6 link-local listener reachable. Enforce IPv6 filtering at the node and bridge.",
            )
            print("Denied IPv6 link-local node listener. Baseline reachable", reachable)
        kube.cmd(
            "exec",
            "-n",
            ns,
            name,
            "--",
            "python3",
            "-IBc",
            r"""
import os,ipaddress
assert not os.path.exists('/var/run/secrets/kubernetes.io')
if os.path.exists('/proc/net/if_inet6'):
    for line in open('/proc/net/if_inet6'):
        ip=ipaddress.IPv6Address(int(line.split()[0],16))
        assert ip.is_loopback or ip.is_link_local
""",
        )
        print("No routable IPv6 address or mounted service token")


if __name__ == "__main__":
    with lab.cli.locked(Path(sys.argv[1]).absolute()):
        test(Path(sys.argv[1]).absolute())
