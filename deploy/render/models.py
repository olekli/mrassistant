"""Private per-installation inference and embedding routes. No implicit billing."""

from decimal import Decimal
import json
from pathlib import Path
import re
import secrets
import sys
import tempfile
import tomllib

from store import ROOT, need, atomic, obj, checked, digest, encode
from mail import save, hidden, resolve
from connectors import dns, endpoints
from site_config import pki
from workloads import STATE, APP, Workload, container, mount, gw, env, empty

SERVICES = {"broker": "inference-broker", "embeddings": "embedding-adapter"}
HOSTS = {"broker": "api.eu.mistral.ai", "embeddings": "api.mistral.ai"}
LABELS = {"broker": "background", "embeddings": "embeddings"}
IDENTIFIER = re.compile(r"[A-Za-z0-9._-]{1,64}")
PODS = {"broker": "inference", "embeddings": "embeddings"}
NEEDS = ("broker", "embeddings")
OPTIONS = (*NEEDS, "email-me")


def options(command):
    cmd = command(
        "models", "Opt into metered background work independently of sessions"
    )
    sub = cmd.add_subparsers(dest="action", required=True)
    for k in NEEDS:
        s = sub.add_parser(k, help="Verify local settings and stage a disabled route")
        if k == "broker":
            s.add_argument(
                "--policy",
                type=Path,
                required=True,
                help="Reviewed copy of the example TOML policy",
            )
        else:
            s.add_argument("--price-revision", required=True)
            s.add_argument("--nanos-per-token", required=True, type=int)
        s.add_argument(
            "--key-file",
            type=Path,
            help="Protected file containing only this provider key",
        )
        s.add_argument("--daily-calls", type=int, required=True)
        s.add_argument(
            "--daily-usd", required=True, help="UTC daily estimate threshold, e.g. 2.50"
        )
    for action in ("enable", "pause", "reconcile"):
        s = sub.add_parser(action)
        s.add_argument("route", choices=OPTIONS if action != "reconcile" else NEEDS)
        if action != "pause":
            s.add_argument("--accept", help="Confirmation printed by the preview")
    sub.add_parser("status")


def directory(site):
    d = site.base / "integrations"
    d.mkdir(exist_ok=True, mode=0o700)
    return checked(d, True)


def path(site, k):
    return directory(site) / (k + ".json")


def bounded(n, lo=1, hi=1000000):
    need(type(n) is int and lo <= n <= hi, "Invalid price, call limit or route size")
    return n


def daily(value):
    need(
        re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,9})?", value),
        "Use USD with up to nine decimal places",
    )
    return bounded(int(Decimal(value) * 10**9), hi=10**15)


def inspect_policy(data):
    sys.path.insert(0, str(ROOT / "examples/pilot"))
    from broker import ACTIVITIES, MODELS

    p = tomllib.loads(data)
    for k, v in dict(
        listen="0.0.0.0:8443",
        certificate_file="/run/tls/tls.crt",
        private_key_file="/run/tls/tls.key",
        mistral_key_file="/run/provider/api-key",
    ).items():
        need(p.get(k) == v, "Keep the packaged in-cluster broker paths and listener")
    need(
        set(p["applications"]) == {"mrassistant"}
        and all(IDENTIFIER.fullmatch(p[k]) for k in ("revision", "price_revision")),
        "Use one application and explicit policy and price revisions",
    )
    app = p["applications"]["mrassistant"]
    need(
        app["credential_file"] == "/run/clients/mrassistant"
        and app["providers"] == ["mistral"]
        and app["regions"] == ["eu"]
        and set(app["activities"]) == set(ACTIVITIES),
        "Expect a dedicated EU broker and all reader capabilities",
    )
    bounded(app["max_in_flight"], 1, 32)
    strict = {
        r["model"]
        for r in p.get("gdpr_strict", [])
        if r.get("provider") == "mistral" and r.get("region") == "eu"
    }
    upper = 0
    for name, r in app["activities"].items():
        model = r["model"]
        need(
            model in app["models"]
            and r["effort"] in MODELS.get(model, set())
            and r["provider"] == "mistral"
            and r["region"] == "eu"
            and r.get("output", "json_schema") == "json_schema",
            "Unsupported background route for " + name,
        )
        if name == "mail_classify":
            need(
                not r.get("disabled") and model in strict,
                "Approve a strict model for pre-assignment mail or leave the broker disabled",
            )
        need(model in p.get("prices", {}), "Add operator-reviewed prices for " + model)
        rate = p["prices"][model]
        price = bounded(rate["input_nanos"])
        bounded(rate["cached_nanos"], 0, price)
        need(
            rate["region_bps"] == 11000, "Review the EU price policy and regional rate"
        )
        # Conservative headroom for the largest accepted JSON request and
        # framing. This is a dispatch threshold, never an upstream invoice.
        amount = price * 1048576 + bounded(rate["output_nanos"]) * bounded(
            r["max_output_tokens"], 1, 32768
        )
        upper = max(upper, (amount * 11000 + 9999) // 10000)
    return p, upper


def active(site, k):
    if k == "email-me":
        return site.s["mail"]["emailMe"]
    return site.s["models"][LABELS[k]] not in ("off", "disabled")


def link_keys(site):
    with tempfile.TemporaryDirectory(dir=directory(site)) as tmp:
        base = Path(tmp)
        ca = pki.authority(base / "ca", "mrassistant inference link")
        ca(
            base / "link",
            "mrassistant broker",
            SERVICES["broker"] + "." + STATE + ".svc",
        )
        return {
            "tls.crt": (base / "link/server.pem").read_text(),
            "tls.key": (base / "link/server.key").read_text(),
            "ca.pem": (base / "ca/ca.pem").read_text(),
            "token": secrets.token_urlsafe(36),
        }


def stage(site, a):
    k = a.action
    need(
        not active(site, k),
        "Pause this route, plan and apply before changing credentials",
    )
    record = {}
    if k == "broker":
        raw = a.policy.read_text()
        need(len(raw) < 65536, "Oversize policy")
        policy, reserve = inspect_policy(raw)
        revision = policy["revision"]
        record.update(policy=raw, link=link_keys(site))
        prior = obj(path(site, k), {})
        need(
            prior.get("policy", raw) == raw
            or prior.get("limits", {}).get("revision") != revision,
            "Change the policy revision when editing routes",
        )
        rate = None
    else:
        rate = bounded(a.nanos_per_token)
        reserve = rate * 16384
        revision = a.price_revision
        need(
            IDENTIFIER.fullmatch(revision),
            "Review and name the embedding price revision",
        )
    threshold = daily(a.daily_usd)
    need(
        threshold >= reserve,
        "Threshold cannot cover even one maximum-size request. Lower route limits or leave it disabled.",
    )
    key = hidden(a.key_file, "Provider key")
    need(
        16 <= len(key) <= 512
        and key.isascii()
        and all(33 <= ord(c) <= 126 for c in key),
        "Use one API key",
    )
    record.update(
        provider=key,
        addresses=resolve(site, HOSTS[k], 443),
        limits=dict(
            revision=revision,
            calls=bounded(a.daily_calls, 1, 100000),
            daily_nanos=threshold,
            reserve_nanos=reserve,
            acknowledged=[],
            embedding_price=rate,
        ),
    )
    atomic(path(site, k), record)
    print(
        "Route is disabled. Local validation only, no provider API call. Review models enable",
        k,
    )


def unresolved(kube, k):
    from maintenance import query

    clause = "=" if k == "embeddings" else "<>"
    data = query(
        kube,
        f"""SELECT coalesce(json_agg(json_build_object(
       'id',id,'activity',activity,'outcome',outcome,'age',started_at,
       'active',finished_at IS NULL AND started_at>now()-interval '10 minutes')
       ORDER BY started_at,id),'[]'::json)
       FROM pilot.model_calls WHERE provider='mistral' AND activity{clause}'mail_embed'
       AND (finished_at IS NULL OR outcome='unknown' OR (estimated_cost_nanos IS NULL
           AND outcome IS DISTINCT FROM 'rejected' AND outcome IS DISTINCT FROM 'not_dispatched'))""",
    )
    return json.loads(data)


def summary(kube):
    from maintenance import query

    return json.loads(
        query(
            kube,
            """SELECT json_build_object(
      'unfiled',(SELECT count(*) FROM pilot.sources WHERE NOT routed AND NOT suppressed),
      'primary_sources',(SELECT count(*) FROM pilot.sources WHERE uid IS NOT NULL AND NOT suppressed),
      'awaiting_summary',(SELECT count(*) FROM pilot.sources WHERE NOT suppressed AND NOT summarized),
      'similar_examples',(SELECT count(*) FROM pilot.sources WHERE similar_example AND NOT suppressed),
      'pending_drafts',(SELECT count(*) FROM pilot.drafts WHERE state='pending'),
      'task_records',(SELECT count(*) FROM pilot.issues),
      'metered_calls_today',(SELECT count(*) FROM pilot.model_calls WHERE started_at>=date_trunc('day',now(),'UTC')),
      'estimated_nanos_today',(SELECT coalesce(sum(estimated_cost_nanos),0) FROM pilot.model_calls WHERE started_at>=date_trunc('day',now(),'UTC'))
      )""",
        )
    )


def limits_info(k, row):
    cfg = row["limits"]
    print(k, "· endpoint", HOSTS[k], "· policy", cfg["revision"])
    print(
        "Maximum calls per UTC day",
        cfg["calls"],
        "· daily threshold USD",
        Decimal(cfg["daily_nanos"]) / 10**9,
        "· per-request headroom USD",
        Decimal(cfg["reserve_nanos"]) / 10**9,
    )
    if k == "broker":
        p, _ = inspect_policy(row["policy"])
        for task, r in p["applications"]["mrassistant"]["activities"].items():
            print(
                " ",
                task,
                "disabled" if r.get("disabled") else r["model"] + " / " + r["effort"],
            )
        print(
            "Eligible mail, thread, task and reply evidence may leave the installation."
        )
    else:
        print(
            "Only opted-in sender examples and eligible matching excerpts outside strict contexts."
        )
    print("Provider pricing can differ. Set a hard billing cap with the provider.")


def command(site, kube, a):
    mode = site.s["models"]
    mail = site.s["mail"]
    if a.action in NEEDS:
        return stage(site, a)
    if a.action == "status":
        for key in NEEDS:
            if path(site, key).exists():
                info = obj(path(site, key))
                limits_info(key, info)
                if site.state.get("mode") == "running":
                    held = info["limits"]["acknowledged"]
                    print(
                        "Unresolved calls",
                        sum(r["id"] not in held for r in unresolved(kube, key)),
                    )
            print(key, "staged on" if active(site, key) else "off")
        print(
            "Filing",
            "broker"
            if active(site, "broker")
            else ("held" if site.state.get("hold_filing") else "manual"),
        )
        if site.state.get("mode") == "running":
            print("Inventory", summary(kube))
        return
    k = a.route
    if a.action == "pause":
        if k == "broker":
            if active(site, k):
                site.state["hold_filing"] = True
                site.save()
            mode["background"] = "off"
            mail["emailMe"] = False
        elif k == "embeddings":
            mode["embeddings"] = "disabled"
        else:
            mail["emailMe"] = False
        print("Existing commands and receipts remain. Pause takes effect on apply.")
        return save(site)
    need(
        site.state.get("mode", "running") == "running" and site.state.get("schema"),
        "Start the reader before enabling external effects",
    )
    key = "broker" if k == "email-me" else k
    p = path(site, key)
    need(p.exists(), "Configure this route first")
    record = obj(p)
    limits_info(key, record)
    acknowledged = record["limits"]["acknowledged"]
    pending = [r for r in unresolved(kube, key) if r["id"] not in acknowledged]
    if pending:
        for r in pending[:20]:
            print(
                " ",
                r["id"],
                r["activity"],
                r["age"],
                r.get("outcome") or "no final receipt",
            )
        print("Total unresolved", len(pending))
    if a.action == "reconcile":
        need(
            pending
            and not any(r["active"] for r in pending)
            and len(acknowledged) + len(pending) <= 1024,
            "Need one to 1024 reviewed historical calls and no recent request in flight",
        )
        print(
            "Check provider receipts independently. Acknowledging may make queued work eligible for a new paid request. Recorded receipts will not change."
        )
        token = digest([site.install, k, "acknowledge", record, pending])[:16]
        if not a.accept:
            print("After independent verification repeat with --accept", token)
            return
        need(a.accept == token, "Outstanding records changed")
        acknowledged.extend(r["id"] for r in pending)
        atomic(p, record)
        return save(site)
    need(not pending, "Review outstanding receipts with models reconcile first")
    counts = summary(kube)
    print("Inventory (upper bounds, including completed tasks)", counts)
    if k == "email-me":
        need(
            active(site, "broker")
            and mail["smtp"] == "enabled"
            and mail["primary"] == "active",
            "Email Me requires an active primary mailbox, known sending identities and a broker",
        )
        print(
            "New authenticated Email Me transcripts for addresses with a configured receiver may create a task and bypass Triage."
        )
    token = digest([site.install, k, "enable", record, counts])[:16]
    if not a.accept:
        print("Review eligible work and limits, then repeat with --accept", token)
        return
    need(a.accept == token, "Configuration or inventory changed. Preview again.")
    if k == "email-me":
        mail["emailMe"] = True
        atomic(
            directory(site) / "email-me.json",
            dict(binding=obj(site.base / "primary.json")["identity"]),
        )
    else:
        mode[LABELS[k]] = k if k == "broker" else "enabled"
        atomic(directory(site) / (k + "-approved.json"), dict(binding=approval(record)))
    save(site)


def approval(record):
    return digest(dict(record, limits=dict(record["limits"], acknowledged=[])))


def attach(state, control, worker):
    site = state.site
    limits = {}
    if active(site, "email-me"):
        need(
            active(site, "broker")
            and site.s["mail"]["smtp"] == "enabled"
            and obj(directory(site) / "email-me.json")["binding"]
            == obj(site.base / "primary.json")["identity"],
            "Review Email Me eligibility before enabling the trigger",
        )
    for route in NEEDS:
        if not active(site, route):
            continue
        r = obj(path(site, route))
        need(
            obj(directory(site) / (route + "-approved.json"), {}).get("binding")
            == approval(r),
            "Preview and approve the current setup with models enable " + route,
        )
        limits[route] = r["limits"]
        name = SERVICES[route]
        w = Workload(site, STATE, name)
        port = 8443 if route == "broker" else 8080
        target = gw.ports(port)
        backend = name + "." + STATE + ".svc"
        provider = w.secret(
            "provider", {"api-key": r["provider"]}, volume=route == "broker"
        )
        c = container(
            site,
            route,
            PODS[route],
            uid=65532 if route == "broker" else 10001,
            request=40,
            memory=384,
            ports=[dict(containerPort=port)],
            readinessProbe=dict(tcpSocket=dict(port=port), periodSeconds=10),
        )
        if route == "broker":
            policy, reserve = inspect_policy(r["policy"])
            need(
                reserve == limits[route]["reserve_nanos"]
                and policy["revision"] == limits[route]["revision"],
                "Check reviewed policy",
            )
            w.config("broker-policy", {"policy.toml": r["policy"]})
            w.secret("broker-tls", {k: r["link"][k] for k in ("tls.crt", "tls.key")})
            w.secret("client-token", {"mrassistant": r["link"]["token"]})
            for volume, location in (
                ("provider", "/run/provider"),
                ("broker-policy", "/etc/inference"),
                ("broker-tls", "/run/tls"),
                ("client-token", "/run/clients"),
            ):
                mount(c, volume, location, True)
            state.secret(
                "broker-client",
                {"ca.pem": r["link"]["ca.pem"], "token": r["link"]["token"]},
            )
            mount(worker, "broker-client", "/run/broker", True)
            worker["args"].extend(
                [
                    "--broker-url",
                    f"https://{backend}:{port}",
                    "--broker-token",
                    "/run/broker/token",
                    "--broker-ca",
                    "/run/broker/ca.pem",
                ]
            )
            env(worker, MRASSISTANT_CHECK_DISPATCH="1")
        else:
            env(
                c,
                MISTRAL_API_KEY=(provider, "api-key"),
                MISTRAL_MAX_BATCH_CHARS="2048",
                HTTP_TIMEOUT_SECONDS="30",
            )
            w.volume("adapter-tmp", empty("8Mi", True))
            mount(c, "adapter-tmp", "/tmp")
            worker["args"].extend(["--embeddings-url", f"http://{backend}:{port}"])
        w.run.append(c)
        w.objects.extend(
            [
                gw.item(
                    "Service",
                    STATE,
                    name,
                    spec=dict(
                        selector=dict(app=name),
                        ports=[dict(port=port, targetPort=port)],
                    ),
                ),
                gw.policy(
                    STATE,
                    name,
                    name,
                    ingress=[{"from": [gw.peer(STATE, APP)], "ports": target}],
                    egress=[dns(), endpoints(r["addresses"], 443)],
                ),
                gw.policy(
                    STATE,
                    "access-" + name,
                    APP,
                    egress=[dns(), {"to": [gw.peer(STATE, name)], "ports": target}],
                ),
                w.deployment(),
            ]
        )
        state.objects.extend(w.objects)
    # This limit is checked in the exact transaction that claims a job.
    env(control, MRASSISTANT_DISPATCH_LIMITS=encode(limits).decode())
