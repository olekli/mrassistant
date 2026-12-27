"""Private per-context terminals with independent owners and a launch fence."""

import datetime as dt
import ipaddress
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from cryptography import x509
from store import DEPLOY, ROOT, Error, need, obj, digest, read, atomic, durable
from workloads import (
    STATE,
    Workload,
    env,
    mount,
    gw,
    claim,
    container,
    empty,
    pvc,
    namespace,
    secret,
)
from mail import save

sys.path.insert(0, str(ROOT / "context-services"))
sys.path.insert(0, str(DEPLOY / "base/sessions"))
import fleet
import guards
import resources as r
from mra_sessions import identity
from mra_sessions.common import COORDINATOR

PROVIDERS = ("codex", "vibe")


def options(command):
    p = command(
        "restrict",
        "Stage strict model routing and Vibe-only access for an existing context",
    )
    p.add_argument("context")
    p = command("sessions", "Enroll enabled context providers and control new launches")
    sub = p.add_subparsers(dest="action", required=True)
    s = sub.add_parser(
        "configure", help="Stage one or both providers under launch hold"
    )
    s.add_argument("--provider", action="append", choices=PROVIDERS, required=True)
    s.add_argument("--capacity", type=int, default=2, choices=range(1, 9))
    sub.add_parser(
        "hold", help="Stage a block on new launches without disabling provisioning"
    )
    sub.add_parser(
        "release",
        help="Check isolation, owners and enrollment before staging new launches",
    )
    sub.add_parser(
        "status", help="Check the configured providers, enrollment and launch policy"
    )
    p = command(
        "provider", "Operate one dedicated login owner through a private terminal"
    )
    p.add_argument(
        "action",
        choices=(
            "status",
            "allowance",
            "login",
            "approve",
            "verify-renewal",
            "disable",
            "logout",
        ),
    )
    p.add_argument("provider", choices=PROVIDERS)


def identities(site, providers, git=None):
    names = [
        "manager",
        "coordinator",
        "issuer",
        "provisioner",
        *("owner-" + p for p in providers),
    ]
    if git:
        names += ["git-setup", *("writer-%02d" % i for i in range(git["writers"]))]
    root = site.base / "session-keys"
    if not root.exists():
        need(
            not any("/sessions-issuer-" in k for k in site.state["objects"]),
            "Missing session keys. Restore the operator backup.",
        )
        with tempfile.TemporaryDirectory(dir=site.base) as tmp:
            home = Path(tmp) / "session-keys"
            home.mkdir(mode=0o700)
            for role in ("services", "workloads"):
                identity.create_root(home / role, role)
            home.rename(root)
            durable(site.base)
    for name in names:
        if name == "issuer" or (root / name).exists():
            continue
        need(
            not any("/sessions-" + name + "-" in k for k in site.state["objects"]),
            "Missing identity. Restore the operator backup.",
        )
        host = (
            name + "." + r.AUTH + ".svc"
            if name.startswith("owner-")
            else COORDINATOR
            if name == "coordinator"
            else None
        )
        identity.service_files(root, name, host)
    return names


def material(site):
    selected = site.s["sessions"]["providers"]
    root = site.base / "session-keys"
    need(root.exists(), "Run sessions configure before planning a fleet")
    approval = obj(site.base / "session-config.json", {})
    need(
        site.s["sessions"]["launchHold"]
        or approval.get("released") == sorted(selected),
        "Apply the launch hold and run sessions release before enabling new sessions",
    )
    names = [
        "manager",
        "coordinator",
        "issuer",
        "provisioner",
        *("owner-" + p for p in selected),
    ]
    if site.s["git"]["mode"] in ("review", "automatic"):
        g = obj(site.base / "git.json")
        names += ["git-setup", *("writer-%02d" % i for i in range(g["writers"]))]
    data = {}
    for role in names:
        directory = root / ("workloads" if role == "issuer" else role)
        files = (
            ["ca.pem", "ca.key"]
            if role == "issuer"
            else ["ca.pem", "client.key", "client.pem"]
            + (
                ["clients.pem", "server.pem", "server.key"]
                if role.startswith("owner-") or role == "coordinator"
                else []
            )
        )
        data[role] = {k: read(directory / k) for k in files}
        for name, value in data[role].items():
            if name in ("server.pem", "client.pem", "ca.pem"):
                cert = x509.load_pem_x509_certificate(value)
                need(
                    (
                        cert.not_valid_after_utc
                        if hasattr(cert, "not_valid_after_utc")
                        else cert.not_valid_after.replace(tzinfo=dt.timezone.utc)
                    )
                    > dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1),
                    "Renew an expired session identity before continuing",
                )
    return data


def configuration(site, gateway, keys):
    s = site.s
    cluster = s["cluster"]
    session = s["sessions"]
    providers = sorted(session["providers"])
    refs = site.release.refs
    install = dict(
        automatic=True,
        legacy=[],
        prepare=[],
        disabled=[],
        adopt={},
        paused=False,
        launch_hold=session["launchHold"],
        providers=providers,
        writers=0,
        git_auto_push=False,
    )
    cohort = (
        "s"
        + digest(
            {
                k: {n: digest(v) for n, v in content.items()}
                for k, content in keys.items()
            }
        )[:15]
    )
    cfg = dict(
        version=2,
        capacity=session["capacity"],
        node=s["node"]["name"],
        node_ipv4=s["node"]["address"],
        storage=cluster["storageClass"],
        api=cluster["api"],
        api_port=cluster["apiPort"],
        api_service=str(ipaddress.ip_network(cluster["serviceCIDR"])[1]),
        installation=install,
        images={p: refs[p] for p in ["control", *providers]},
        owners={p: refs["owner-" + p] for p in providers},
        gateway=gateway,
        pilot_image=refs["application"],
        cohort=cohort,
        archive_operator=site.state.get("probe", {}).get("operator"),
    )
    if s["git"]["mode"] != "disabled":
        import repositories

        repositories.configure(site, cfg)
    return fleet.validate(cfg)


def generated(site, cfg, keys):
    for ns in (r.AUTH, r.CONTROL):
        yield from namespace(ns)
    for role, content in keys.items():
        ns = (
            r.AUTH
            if role.startswith("owner-")
            else STATE
            if role == "coordinator"
            else r.CONTROL
        )
        yield secret(ns, "sessions-" + role + "-" + cfg["cohort"], content)
    for group in ("admission", "rbac", "owners", "control", "git"):
        for o in fleet.render(cfg, group):
            if (
                group == "git"
                and site.s["git"]["mode"] == "paused"
                and o["kind"] != "PersistentVolumeClaim"
            ):
                continue
            if o["kind"] == "Deployment" and o["metadata"]["name"] == r.MANAGER:
                env(
                    o["spec"]["template"]["spec"]["containers"][0],
                    MRA_STORAGE_CLASS=cfg["storage"],
                )
            if (
                o["kind"] == "Deployment"
                and o["metadata"]["name"] == "sessions-git-setup"
            ):
                import repositories

                yield repositories.mount_owner(site, o)
            if o["kind"] == "PersistentVolumeClaim":
                o["spec"]["storageClassName"] = cfg["storage"]
            yield o
    if site.s["git"]["mode"] != "disabled":
        target = cfg["git_ssh"]
        yield r.policy(
            r.CONTROL,
            "mrassistant-rekey",
            "mrassistant-rekey",
            ingress=[],
            egress=[
                {
                    "to": [{"ipBlock": {"cidr": target["ipv4"] + "/32"}}],
                    "ports": [{"protocol": "TCP", "port": target["port"]}],
                }
            ],
        )
    yield from files(site, cfg["gateway"])


def files(site, gateway):
    w = Workload(site, STATE, "file-runtime")
    w.volume("exports", pvc("transfer"))
    w.volume("files", pvc("files"))
    yield claim(site, STATE, "files", site.s["storage"]["filesGiB"])
    for kind in ("files", "publisher"):
        path = gw.SOCKET if kind == "files" else "/transfer/publisher/exports.sock"
        flags = [] if kind == "files" else ["--publisher"]
        c = container(
            site,
            kind,
            "application",
            args=["file-runtime", "--root", "/files", "--socket", path, *flags],
            memory=512,
        )
        env(c, MRASSISTANT_TRANSFER_SOCKET="/transfer/publisher/exports.sock")
        w.volume(kind + "-tmp", empty("32Mi"))
        mount(c, kind + "-tmp", "/tmp")
        mount(c, "files", "/files")
        mount(c, "exports", "/transfer", True)
        if kind == "publisher":
            c["readinessProbe"] = dict(
                exec={
                    "command": [
                        "python3",
                        "-IBc",
                        "import os,time; assert time.time()-os.stat('/tmp/mra-publisher-ready').st_mtime<120",
                    ]
                },
                periodSeconds=10,
            )
        w.run.append(c)
    yield from w.objects
    yield from gw.backend(gateway, "files", w.deployment())


def attach(w, state, gateway):
    site = w.site
    if not site.s["sessions"]["providers"]:
        return
    keys = material(site)
    cfg = configuration(site, gateway, keys)
    w.objects.extend(generated(site, cfg, keys))
    w.objects.append(r.pvc(STATE, "transfer", "16Mi", cfg["storage"]))
    w.volume("archives", pvc("files"))
    worker = next(v for v in w.run if v["name"] == "mailbox")
    mount(worker, "archives", "/files", True)
    env(worker, MRASSISTANT_FILE_ROOT="/files")
    w.volume("exports", pvc("transfer"))
    mount(state, "exports", "/transfer")
    for item in fleet.coordinator(cfg):
        if item["kind"] == "ConfigMap":
            w.config("session-policy", item["data"])
        else:
            w.objects.append(item)
    w.volume("session-control", empty("4Mi", True))
    w.volume("coordinator-key", r.secret("sessions-coordinator-" + cfg["cohort"]))
    w.volume("coordinator-tmp", empty("32Mi"))
    c = container(
        site,
        "coordinator",
        "control",
        args=["coordinator"],
        memory=384,
        request=36,
        ports=[dict(containerPort=8443, name="sessions-tls")],
        readinessProbe=dict(tcpSocket={"port": 8443}, periodSeconds=5),
    )
    mount(c, "coordinator-key", "/run/service", True)
    mount(c, "coordinator-tmp", "/tmp")
    for side in (state, c):
        mount(side, "session-control", "/session-control")
    mount(state, "session-policy", "/session-policy", True)
    env(
        state,
        MRASSISTANT_SESSION_POLICY="/session-policy/policy.json",
        MRASSISTANT_SESSION_CONTROL="/session-control",
        MRASSISTANT_TRANSFER_DIR="/transfer",
    )
    w.run.append(c)


def verify_admission(kube, desired):
    definitions = [
        x for x in desired.values() if x["kind"].startswith("ValidatingAdmissionPolicy")
    ]
    if not definitions:
        return
    for attempt in range(25):
        actual = list(
            kube.lookup({str(i): x for i, x in enumerate(definitions)}).values()
        )
        errors = guards.check(definitions, actual)
        if not errors:
            return
        if not all("pending" in error for error in errors):
            break
        time.sleep(1)
    raise Error("Admission policy verification failed · " + ", ".join(errors[:3]))


def admin(kube, provider, action, interactive=False):
    cmd = ["exec", "-n", r.AUTH, "deploy/owner-" + provider]
    if interactive:
        need(
            sys.stdin.isatty() and sys.stdout.isatty(),
            "Use an interactive operator terminal",
        )
        cmd += ["-it"]
    cmd += [
        "--",
        "/usr/local/bin/python3" if provider == "vibe" else "/usr/bin/python3",
        "-IBu",
        "/opt/session/start.py",
        "admin",
        action,
    ]
    if interactive:
        subprocess.run([*kube.exe[:-1], *cmd], check=True)
    else:
        return json.loads(kube.cmd(*cmd).stdout)


def status(site, kube, check=False):
    from maintenance import query
    from render import render

    providers = site.s["sessions"]["providers"]
    if not providers:
        print("Context sessions disabled")
        need(not check, "No providers configured")
        return
    verify_admission(kube, render(site))
    health = {}
    for provider in providers:
        v = admin(kube, provider, "status")
        health[provider] = v.get("enabled") and not v.get("pending")
        print(provider, "enabled" if health[provider] else "sign in required")
    result = json.loads(
        query(
            kube,
            """SELECT json_build_object('paused',paused,'held',launch_hold,'providers',providers,
       'eligible', (SELECT count(*) FROM pilot.workspace_intents WHERE desired='active'),
       'ready', (SELECT count(*) FROM pilot.workspace_intents WHERE desired='active' AND phase='ready' AND transferred=revision),
       'excluded', (SELECT count(*) FROM pilot.workspaces WHERE cardinality(providers)=0))
       FROM pilot.workspace_installation""",
        )
    )
    print("Workspaces", result)
    if check:
        need(
            all(health.values())
            and result["providers"] == sorted(providers)
            and not result["paused"]
            and result["eligible"] > 0
            and result["eligible"] == result["ready"],
            "Check enabled logins, pending claims and enrollment before releasing launches",
        )


def command(site, kube, a):
    cfg = site.s["sessions"]
    if a.command == "restrict":
        from maintenance import query

        need(
            re.fullmatch("[a-z][a-z0-9_-]{0,31}", a.context)
            and a.context != "briefing",
            "Invalid context name",
        )
        need(
            query(
                kube,
                "SELECT count(*) FROM pilot.contexts WHERE NOT archived AND name='"
                + a.context
                + "'",
            )
            == "1",
            "Add this context in the reader first",
        )
        if a.context not in site.s["strictContexts"]:
            site.s["strictContexts"].append(a.context)
        print(
            "Restricting",
            a.context,
            "also applies to existing messages. A later policy edit cannot downgrade retained strict data.",
        )
        return save(site)
    if a.command == "provider":
        need(a.provider in cfg["providers"], "Provider disabled")
        if a.action == "status":
            print(admin(kube, a.provider, "status"))
        else:
            admin(kube, a.provider, a.action, True)
            if a.action == "login":
                print(
                    "Run provider approve",
                    a.provider,
                    "in a fresh terminal to confirm this identity.",
                )
        return
    if a.action == "status":
        return status(site, kube)
    if a.action == "configure":
        need(len(set(a.provider)) == len(a.provider), "Only specify each provider once")
        cfg.update(providers=sorted(a.provider), capacity=a.capacity, launchHold=True)
        identities(site, cfg["providers"])
    elif a.action == "release":
        status(site, kube, True)
        cfg["launchHold"] = False
        atomic(
            site.base / "session-config.json", dict(released=sorted(cfg["providers"]))
        )
    elif a.action == "hold":
        cfg["launchHold"] = True
    if cfg["launchHold"]:
        atomic(site.base / "session-config.json", dict(released=[]))
    save(site)
