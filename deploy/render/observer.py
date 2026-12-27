"""Opt-in upstream Fetchmail observer. No mounted mailbox, account files or Kubernetes token."""

from store import need, obj, atomic
from workloads import STATE, APP, OWNER, Workload, container, mount, gw
from mail import save, host_name
from connectors import dns
import re

NAME = "poll-observer"


def options(command):
    cmd = command("fetchmail", "Monitor an optional external Fetchmail log")
    subs = cmd.add_subparsers(dest="action", required=True)
    s = subs.add_parser("configure", help="Pin an existing log-only claim in " + STATE)
    s.add_argument("--claim", required=True)
    s.add_argument("--file", default="fetchmail.log")
    s.add_argument(
        "--host",
        action="append",
        required=True,
        help="Expected IMAP host, repeat for each account",
    )
    s.add_argument(
        "--interval", type=int, required=True, help="Polling interval in seconds"
    )
    s.add_argument(
        "--uid", type=int, default=1000, help="Non-root UID/GID with log read access"
    )
    subs.add_parser("disable")


def read_claim(site, kube, name):
    need(
        re.fullmatch(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?", name),
        "Use a dedicated named claim",
    )
    resource = kube.get("pvc", name, STATE)
    need(
        resource,
        "Create a separate log-only PVC in " + STATE + " before enabling the observer",
    )
    m = resource["metadata"]
    need(
        m.get("labels", {}).get("mrassistant.io/log-source") == "fetchmail"
        and OWNER not in m["labels"]
        and resource["status"]["phase"] == "Bound"
        and not m.get("deletionTimestamp")
        and "PersistentVolumeClaim/" + STATE + "/" + name
        not in site.state.get("objects", {}),
        "Use a bound, external, dedicated claim with label mrassistant.io/log-source=fetchmail",
    )
    return m["uid"]


def validate(record):
    need(
        1 <= record["interval"] <= 86400
        and 0 < record["uid"] < 2**31
        and re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,126}", record["file"]),
        "Use a plain file name, non-root UID and polling interval of 1–86400 seconds",
    )
    names = record["hosts"]
    need(
        1 <= len(names) <= 32 and names == sorted(set(host_name(n) for n in names)),
        "Use one to thirty-two distinct hostnames",
    )


def command(site, kube, a):
    if a.action == "disable":
        site.s["mail"]["fetchmail"] = "disabled"
    else:
        record = dict(
            claim=a.claim,
            binding=read_claim(site, kube, a.claim),
            file=a.file,
            uid=a.uid,
            interval=a.interval,
            hosts=sorted(h.lower() for h in a.host),
        )
        validate(record)
        atomic(site.base / "fetchmail.json", record)
        site.s["mail"]["fetchmail"] = "enabled"
        print(
            "Read-only log mount for the observer only. Back up the external log separately."
        )
    save(site)


def preflight(site, kube):
    if site.s["mail"]["fetchmail"] == "enabled":
        r = obj(site.base / "fetchmail.json")
        need(
            read_claim(site, kube, r["claim"]) == r["binding"],
            "Recheck and configure the replacement log claim",
        )


def attach(state, worker):
    site = state.site
    if site.s["mail"]["fetchmail"] == "disabled":
        return
    r = obj(site.base / "fetchmail.json")
    validate(r)
    w = Workload(site, STATE, NAME)
    w.secret("poll-hosts", {"hosts": "\n".join(r["hosts"]) + "\n"})
    w.volume(
        "poll-log",
        dict(persistentVolumeClaim=dict(claimName=r["claim"], readOnly=True)),
    )
    c = container(
        site,
        "monitor",
        "fetchmail",
        args=[
            "--log",
            "/logs/" + r["file"],
            "--hosts",
            "/run/polls/hosts",
            "--interval",
            str(r["interval"]),
        ],
        uid=r["uid"],
        request=16,
        memory=128,
        ports=[dict(containerPort=8080)],
        readinessProbe=dict(tcpSocket=dict(port=8080), periodSeconds=10),
    )
    mount(c, "poll-log", "/logs", True)
    mount(c, "poll-hosts", "/run/polls", True)
    w.run.append(c)
    deployment = w.deployment()
    # Do not let fsGroup change permissions on an externally owned volume.
    sec = deployment["spec"]["template"]["spec"]["securityContext"]
    sec.pop("fsGroup")
    sec.pop("fsGroupChangePolicy")
    # Only the monitor receives this volume. Host inventory contains no credentials.
    next(v for v in w.volumes if v["name"] == "poll-hosts")["secret"]["defaultMode"] = (
        0o444
    )
    w.objects.extend(
        [
            gw.policy(
                STATE,
                NAME,
                NAME,
                egress=[],
                ingress=[{"from": [gw.peer(STATE, APP)], "ports": gw.ports(8080)}],
            ),
            gw.policy(
                STATE,
                "observe-polls",
                APP,
                egress=[dns(), {"to": [gw.peer(STATE, NAME)], "ports": gw.ports(8080)}],
            ),
            gw.item(
                "Service",
                STATE,
                NAME,
                spec=dict(
                    selector=dict(app=NAME), ports=[dict(port=8080, targetPort=8080)]
                ),
            ),
            deployment,
        ]
    )
    worker["args"].extend(["--fetchmail-monitor", NAME + "." + STATE + ".svc:8080"])
    state.objects.extend(w.objects)
