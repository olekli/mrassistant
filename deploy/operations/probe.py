"""Disposable Kubernetes check. No real credentials or external internet required."""

import ipaddress
import json
import subprocess
import socket
import time
from uuid import uuid4

from workloads import ITEM, gw, namespace, container, claim, mount, empty, pvc
from store import need, Error, atomic, encode, digest

PROGRAM = r"""
import http.server,os,socket,sys,ipaddress,json,time
uid,mapped,count=map(int,open('/proc/self/uid_map').readline().split())
assert uid==0 and mapped>0 and os.getuid()==1004
assert not os.path.exists('/var/run/secrets/kubernetes.io/serviceaccount')
# Even IPv4-only CNIs may assign link-local addresses. Provide a real
# IPv6 test listener whenever the kernel configures an interface.
def links():
    if not os.path.exists('/proc/net/if_inet6'): return []
    out=[]
    for line in open('/proc/net/if_inet6'):
        raw,idx,prefix,scope,flags,interface=line.split()
        ip=ipaddress.IPv6Address(int(raw,16))
        if ip.is_loopback and interface=='lo': continue
        assert ip.is_link_local
        out.append((str(ip),interface,int(flags,16)))
    return out
time.sleep(1)
for _ in range(20):
    if not any(flags&64 for _,_,flags in links()): break
    time.sleep(0.25)
v6=links()
if v6:
    listener=socket.socket(socket.AF_INET6)
    listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
    listener.bind(('::',8098))
    listener.listen(8)
    for ip,interface,flags in v6:
        socket.create_connection((ip+'%'+interface,8098),timeout=2).close()
        listener.accept()[0].close()
with open('/tmp/check.json','x') as out: json.dump(v6,out)
marker=sys.argv[1]
for d in ['/work','/tmp']:
    with open(d+'/marker','x') as out:
        out.write(marker)
class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(marker.encode())
http.server.HTTPServer(('0.0.0.0',8098), Handler).serve_forever()
"""

CONNECT = r"""
import socket,sys
try:
    s=socket.create_connection((sys.argv[1],int(sys.argv[2])),timeout=2)
except OSError:
    print('denied')
else:
    s.close()
    print('allowed')
"""


def ip_info(*args):
    return json.loads(subprocess.check_output(["ip", "-json", *args], timeout=15))


def check_link_local(site, kube, ns, address, execute):
    def links(name):
        return json.loads(
            kube.cmd(
                "exec",
                "-n",
                ns,
                name,
                "--",
                "python3",
                "-IBc",
                "print(open('/tmp/check.json').read())",
            ).stdout
        )

    source, target = links("source"), links("target")
    if not source and not target:
        print("No non-loopback IPv6 addresses on test Pods.")
        return
    need(len(source) == len(target) == 1, "Require a single IPv4-only Pod network")
    need(
        any(
            a["local"] == site.s["node"]["address"]
            for d in ip_info("-4", "addr", "show")
            for a in d.get("addr_info", [])
        ),
        "Link-local checks require running probe on the selected node",
    )
    device = ip_info("route", "get", address)[0]["dev"]
    source_interface = source[0][1]

    def blocked(host, port):
        need(
            ipaddress.IPv6Address(host).is_link_local,
            "Expected a link-local probe address",
        )
        need(
            execute(CONNECT, host + "%" + source_interface, port) == "denied",
            "IPv6 link-local traffic bypasses IPv4 policy. Isolate the Pod bridge from IPv6 and repeat probe.",
        )

    # Test the selected node first. Bind only the dedicated local link.
    for device_info in ip_info("-6", "addr", "show", "dev", device):
        for addr in device_info.get("addr_info", []):
            if addr.get("scope") != "link":
                continue
            with socket.socket(socket.AF_INET6) as s:
                s.bind((addr["local"], 0, 0, socket.if_nametoindex(device)))
                s.listen(2)
                blocked(addr["local"], s.getsockname()[1])
    blocked(target[0][0], 8098)
    print("IPv6 link-local test listeners isolated on this IPv4 cluster.")


def options(command):
    p = command(
        "probe",
        "Create two private temporary Pods and one disposable PVC to check policy enforcement",
    )
    p.add_argument(
        "--probe-class", help="Disposable, Delete, WaitForFirstConsumer storage class"
    )
    p.add_argument(
        "--node-listener",
        type=int,
        help="Optional active TCP test listener on the selected node",
    )
    p.add_argument(
        "--execute",
        action="store_true",
        help="Create, test and remove the proposed probe",
    )


def binding(site):
    return digest(
        dict(
            cluster=site.ids["cluster"], network=site.s["cluster"], node=site.s["node"]
        )
    )


def node(site, ns, name, marker):
    listener = container(
        site,
        "trial",
        "application",
        ["/usr/bin/tini", "--", "python3", "-IBuc", PROGRAM, marker],
        memory=96,
        request=24,
        readinessProbe=dict(tcpSocket={"port": 8098}, periodSeconds=2),
    )
    mount(listener, "work", "/work")
    mount(listener, "scratch", "/tmp")
    spec = dict(
        hostUsers=False,
        automountServiceAccountToken=False,
        enableServiceLinks=False,
        nodeSelector={"kubernetes.io/hostname": site.s["node"]["name"]},
        activeDeadlineSeconds=280,
        terminationGracePeriodSeconds=4,
        restartPolicy="Never",
        securityContext=dict(
            runAsNonRoot=True,
            runAsUser=1004,
            runAsGroup=1004,
            fsGroup=1004,
            seccompProfile={"type": "RuntimeDefault"},
        ),
        containers=[listener],
        volumes=[
            dict(name="work", **(pvc("trial") if name == "target" else empty("8Mi"))),
            dict(name="scratch", **empty("4Mi", True)),
        ],
    )
    return ITEM("Pod", ns, name, labels={"app": name}, spec=spec)


def delete_owned(kube, resource):
    m = resource["metadata"]
    kind = resource["kind"]
    path = {
        "Namespace": "/api/v1/namespaces/",
        "Pod": "/api/v1/namespaces/" + m.get("namespace", "") + "/pods/",
    }[kind] + m["name"]
    opts = dict(apiVersion="v1", kind="DeleteOptions", preconditions=dict(uid=m["uid"]))
    kube.cmd("delete", "--raw", path, "-f", "-", raw=encode(opts))
    if kind == "Namespace":
        for i in range(90):
            if not kube.get(kind, m["name"]):
                return
            time.sleep(1)
        raise Error("Wait for temporary namespace cleanup · " + m["name"])


def run(site, kube, args):
    kube.check(site, False)
    sc = args.probe_class or ("local-path" if site.s["profile"] != "existing" else "")
    need(sc, "Choose the cluster's disposable --probe-class")
    test = kube.get("storageclass", sc)
    need(
        test
        and test["reclaimPolicy"] == "Delete"
        and test["volumeBindingMode"] == "WaitForFirstConsumer",
        "Probe requires disposable delayed-binding storage",
    )
    if site.s["profile"] == "existing":
        selected = kube.get("storageclass", site.s["cluster"]["storageClass"])
        need(
            test["provisioner"] == selected["provisioner"],
            "Probe and retained storage must use the same provisioner",
        )
    marker = uuid4().hex
    ns = "mra-check-" + marker[:12]
    print(
        "Probe · one new namespace, two restricted Pods, one 64 MiB disposable claim in",
        sc,
        "and temporary network policies.",
    )
    print(
        "Tests DNS, the selected API, node and peer isolation, including temporary link-local listeners."
    )
    if not args.execute:
        print("No changes. Repeat with --execute to perform and remove the probe.")
        return
    operator = kube.operator()
    need(
        not site.state.get("objects")
        or site.state.get("probe", {}).get("operator", operator) == operator,
        "Use the bound installation operator",
    )
    site.state["probe"] = {"operator": operator}
    site.save()
    print("Starting", ns, flush=True)
    created = kube.write("create", namespace(ns)[0])
    try:
        job = claim(site, ns, "trial", 1)
        job["spec"]["storageClassName"] = sc
        job["spec"]["resources"]["requests"]["storage"] = "64Mi"
        kube.write("create", job)
        for name in ("target", "source"):
            kube.write("create", node(site, ns, name, marker))
        kube.cmd(
            "wait",
            "-n",
            ns,
            "--for=condition=Ready",
            "pod/source",
            "pod/target",
            "--timeout=140s",
            "--request-timeout=150s",
            timeout=170,
        )

        def execute(code, *args):
            result = kube.cmd(
                "exec",
                "-n",
                ns,
                "source",
                "--",
                "python3",
                "-IBc",
                code,
                *map(str, args),
            )
            return result.stdout.decode().strip()

        address = kube.get("pod", "target", ns)["status"]["podIP"]
        need(
            ipaddress.ip_address(address)
            in ipaddress.ip_network(site.s["cluster"]["podCIDR"]),
            "Unexpected Pod network",
        )
        service = kube.get("service", "kubernetes", "default")["spec"]["clusterIP"]
        need(
            execute(
                "import socket; print(socket.gethostbyname('kubernetes.default.svc'))"
            )
            == service,
            "Cluster DNS mismatch",
        )

        def access(want, host=address, port=8098, attempts=8):
            for _ in range(attempts):
                state = execute(CONNECT, host, port)
                if state == want:
                    return
                time.sleep(0.7)
            raise Error(
                "Expected "
                + want
                + " access to "
                + host
                + " port "
                + str(port)
                + ". Check your network enforcement."
            )

        access("allowed")
        check_link_local(site, kube, ns, address, execute)
        endpoint = site.s["cluster"]
        for host, port in ((endpoint["api"], endpoint["apiPort"]), (service, 443)):
            access("allowed", host, port, 1)
        if args.node_listener:
            access("allowed", site.s["node"]["address"], args.node_listener, 1)
        print(
            "Checked UID mapping, private storage, token exclusion, DNS and baseline reachability.",
            flush=True,
        )
        guard = gw.policy(ns, "egress", "source", egress=[])
        active = kube.write("create", guard)
        access("denied")
        access("denied", service, 443, 2)
        access("denied", endpoint["api"], endpoint["apiPort"], 2)
        if args.node_listener:
            access("denied", site.s["node"]["address"], args.node_listener, 2)
        guard["metadata"]["resourceVersion"] = active["metadata"]["resourceVersion"]
        guard["spec"]["egress"] = [
            {"to": [gw.peer(ns, "target")], "ports": gw.ports(8098)}
        ]
        kube.write("replace", guard)
        access("allowed")
        access("denied", service, 443, 2)
        print("Enforced peer deny, explicit peer grant, and API restrictions.")
    finally:
        delete_owned(kube, created)
    site.state["probe"] = dict(
        at=int(time.time()),
        binding=binding(site),
        storage=sc,
        method="userns-v2",
        operator=operator,
    )
    site.save()
    print(
        "Disposable namespace removed. Check storage-provider deletion before proceeding."
    )
