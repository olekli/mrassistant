"""Health reports contain counters and component names only."""

import http.client
import json
import ssl
import time
import socket
from store import need, Error
from workloads import STATE, APP
from reconcile import snapshot
from boundaries import exclusive
from render import render


def fetch(host, path, ca, target=None, method="GET", expected=200):
    ctx = ssl.create_default_context(cafile=str(ca))
    conn = http.client.HTTPSConnection(host, context=ctx, timeout=10)
    if target:
        conn._create_connection = lambda addr, *args: socket.create_connection(
            (target, 443), 10
        )
    try:
        conn.request(
            method, path, headers={"Accept": "application/json", "x-mra-protocol": "1"}
        )
        answer = conn.getresponse()
        need(
            answer.status == expected,
            f"Unexpected HTTPS status for {host}{path} ({answer.status})",
        )
        if expected == 200:
            return json.loads(answer.read(524289))
    except socket.gaierror:
        raise Error(
            f"Cannot resolve {host}. Check private DNS and persistent host entries "
            "for the gateway and issuer, especially after reboot."
        ) from None
    except (OSError, http.client.HTTPException, ValueError):
        raise Error(
            "HTTPS verification failed for "
            + host
            + ". Check private routing, server trust and workload health."
        ) from None
    finally:
        conn.close()


def desktop(site):
    d = site.s["desktop"]
    issuer = d["issuer"]
    gateway = d["origin"][8:]
    host = issuer[8:]
    ca = site.ca if d["identity"] == "bundled" else site.base / "tls/issuer-ca.pem"
    info = fetch(gateway, "/.well-known/mrassistant", site.ca)
    need(
        info["issuer"] == issuer
        and info["client_id"] == "mrassistant-desktop"
        and info["audience"] == "mrassistant"
        and info["min_protocol"] <= 1 <= info["max_protocol"],
        "Gateway identity or protocol mismatch",
    )
    fetch(gateway, "/api/v1/capabilities", site.ca, expected=401)
    doc = fetch(host, "/.well-known/openid-configuration", ca)
    need(
        doc["issuer"] == issuer
        and "S256" in doc["code_challenge_methods_supported"]
        and doc["jwks_uri"] == issuer + "/.well-known/jwks.json"
        and all(
            doc[name + "_endpoint"].startswith(issuer + "/")
            for name in ("authorization", "token", "revocation")
        ),
        "Incompatible OAuth discovery",
    )
    need(fetch(host, "/.well-known/jwks.json", ca)["keys"], "No issuer signing keys")
    if d["identity"] == "bundled":
        fetch(host, "/admin/clients", ca, expected=404)
    print(
        "Verified trusted HTTPS, issuer discovery, signing keys and denial without a login."
    )


# Aggregate in the trusted state container. Never copy a status response with
# addresses, account names or context metadata into a support log.
METRICS = """
import json,subprocess
live=json.loads(subprocess.check_output(
    ["mrassistant","prototype","--dir","/runtime/home","status"],
    stderr=subprocess.DEVNULL,timeout=10))["live"]
m=live.get("mail_sync") or {}
f=live.get("fetchmail") or {}
print(json.dumps([m.get("last_success"),m.get("ok"),f.get("ok"),live.get("sender_online")]))
"""


def counters(kube):
    p = kube.cmd(
        "exec",
        "-n",
        STATE,
        "deployment/" + APP,
        "-c",
        "state",
        "--",
        "python3",
        "-IB",
        "-c",
        METRICS,
    )
    row = json.loads(p.stdout)
    need(
        isinstance(row, list)
        and len(row) == 4
        and (type(row[0]) is int or row[0] is None)
        and all(type(x) is bool or x is None for x in row[1:]),
        "Unexpected status counters",
    )
    return row


def age(epoch):
    if epoch is None:
        return "never"
    seconds = int(time.time() - epoch)
    return "clock mismatch" if seconds < -60 else str(max(0, seconds)) + "s ago"


def summary(site, kube, running):
    from maintenance import activity
    from site_config import inspect_tls

    saved = site.state.get("backup", {})
    d = site.release.data
    print(
        "Release",
        site.state.get("versionName", "none"),
        "· operator",
        d["version"],
        "· schema",
        site.state.get("schema", "none"),
        "→",
        d["schema"],
        "· protocol",
        d["protocol"]["min"],
        "to",
        d["protocol"]["max"],
    )
    print(
        "Lifecycle",
        site.state.get("mode", "new"),
        "·",
        sum(k.startswith("PersistentVolumeClaim/") for k in site.state["objects"]),
        "managed claims",
    )
    if site.state.get("release") and site.release.id != site.state["release"]:
        print("The selected release differs from the active release.")
    if saved:
        print(
            "Backup",
            age(saved.get("created")),
            "·",
            saved.get("bytes", "?"),
            "encrypted bytes",
            "· verified",
            age(saved.get("verified_at")),
        )
    else:
        print("No recorded backup.")
    inspect_tls(site.base, site.s)
    print("Gateway certificate dates, key pairs and names checked.")
    if not running:
        print("Live counters unavailable while the state service is stopped.")
        return
    a = activity(kube)
    caps = site.s["sessions"]
    print(
        "Triage candidates pending filing",
        a["unfiled"],
        "· held mail",
        a["held"],
        "· pending flag changes",
        a["flags"],
        "· flagged problems",
        a["skip_flags"],
        "· deferred",
        a["deferred_flags"],
    )
    print(
        "Worker",
        "online" if a["worker"] else "stale",
        "· last scan age (s)",
        a["last_scan"],
        "· blocked model activities",
        a["blocked"],
        "· unresolved calls",
        a["unknown_models"],
    )
    print(
        "In progress",
        a["sending"],
        "submissions · uncertain",
        a["uncertain"],
        "· pending session approvals",
        a["approvals"],
    )
    if caps["providers"]:
        print(
            "Terminals",
            a["sessions"],
            "of",
            caps["capacity"],
            "· waiting",
            a["session_waiters"],
            "· provider heartbeats",
            a["providers_fresh"],
            "· spare Git keys",
            a["free_git_keys"],
            "· launch hold",
            caps["launchHold"],
        )
    need(
        a["schema"] == site.state.get("schema"),
        "Installed database and journal disagree. Finish the interrupted migration.",
    )
    epoch, ok, monitor, sender = counters(kube)
    m = site.s["mail"]

    def health(value):
        return "unknown" if value is None else "ok" if value else "check required"

    if m["primary"] != "disabled":
        print("Mail sync", health(ok), "· last successful pull", age(epoch))
    if m["fetchmail"] == "enabled":
        print("Fetchmail", health(monitor))
    if m["smtp"] != "disabled":
        print("Sender", health(sender))


def status(site, kube, mode):
    desired = render(site)
    if mode == "verify":
        delta, _ = snapshot(site, kube, desired)
        need(not delta, "Deployment does not match the reviewed release")
        exclusive(site, kube)
        from sessions import verify_admission

        verify_admission(kube, desired)
    healthy = True
    missing_image = False
    running = False
    stopped = site.state.get("mode") in ("stopped", "restoring", "recovered")
    for name, obj in desired.items():
        if obj["kind"] != "Deployment":
            continue
        _, ns, app = name.split("/")
        seen = kube.get("deployment", app, ns)
        st = seen.get("status", {})
        required = 0 if stopped else obj["spec"]["replicas"]
        ok = bool(
            seen
            and st.get("observedGeneration") == seen["metadata"]["generation"]
            and st.get("availableReplicas", 0) == required
            and st.get("updatedReplicas", 0) == required
        )
        print(
            f"{app:28s}", ("ready" if required else "stopped") if ok else "unavailable"
        )
        if app == APP:
            running = ok and required > 0
        if not ok:
            healthy = False
        if mode == "doctor" or not ok:
            for pod in kube.json("get", "pods", "-n", ns, "-l", "app=" + app)["items"]:
                st = pod["status"]
                for c in st.get("initContainerStatuses", []) + st.get(
                    "containerStatuses", []
                ):
                    k, v = next(iter(c["state"].items()))
                    if k == "waiting" and v.get("reason") == "ErrImageNeverPull":
                        missing_image = True
                    print(
                        " ",
                        c["name"],
                        k,
                        v.get("reason", ""),
                        "· restarts",
                        c["restartCount"],
                    )
    s = site.s
    for feature, value in [
        ("primary mail", s["mail"]["primary"]),
        ("sending", s["mail"]["smtp"]),
        ("Todoist adapter", s.get("todoist", "disabled")),
        ("background models", s["models"]["background"]),
        (
            "automatic filing",
            "broker"
            if s["models"]["background"] == "broker"
            else "held"
            if site.state.get("hold_filing")
            else "manual",
        ),
        ("embeddings", s["models"]["embeddings"]),
        ("sessions", ", ".join(s["sessions"]["providers"]) or "disabled"),
        ("Git", s["git"]["mode"]),
    ]:
        print(f"{feature:28s}", value)
    summary(site, kube, running)
    if mode == "doctor" and healthy and running:
        desktop(site)
    if mode == "verify":
        need(healthy and running, "Wait for readiness or run doctor")
        desktop(site)
        from compatibility import record

        need(
            site.state.get("release") == site.release.id,
            "Select the applied release to record verification",
        )
        record(site)
        site.connection()
    if missing_image:
        raise Error(
            "A local image is missing. Check node disk space. Run images verify "
            "and images import with the same release, then retry the interrupted operation."
        )
    if not healthy and mode == "doctor":
        raise Error(
            "Workloads unavailable. Check Pod events, storage bindings, node readiness "
            "and available resources on the selected cluster."
        )
    if not healthy:
        raise Error("Check unavailable workloads with doctor")
