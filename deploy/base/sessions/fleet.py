"""One reviewed workspace template, admission envelope and installation for all contexts."""

from __future__ import annotations

import ipaddress
import json
import re

import resources as r

CONTROL = r.CONTROL
MANAGED = "mrassistant.io/managed"
LABEL = "mrassistant.io/workspace"
ACTOR = f"system:serviceaccount:{CONTROL}:provisioner"
MANAGER = f"system:serviceaccount:{CONTROL}:manager"
ROLES = {"observer": "mrassistant-session-observer", "manager": "mrassistant-session-manager"}
GROUP = "rbac.authorization.k8s.io"
NET = "networking.k8s.io"
BASE_ID = "00000000-0000-4000-8000-000000000001"
PREFIX = "mra-ws-"
UUID_RE = "^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$"


def validate(cfg):
    if (
        cfg["version"] != 2
        or cfg["capacity"] not in range(1, 17)
        or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,62}", cfg["node"])
    ):
        raise ValueError("Invalid installation limits")
    ipaddress.IPv4Address(cfg["node_ipv4"])
    providers = tuple(cfg["installation"].get("providers", ("codex","vibe")))
    if not providers or len(set(providers)) != len(providers) or not set(providers) <= {"codex","vibe"}:
        raise ValueError("Invalid provider set")
    for group, names in (("images", ("control", *providers)), ("owners", providers)):
        if set(cfg[group]) != set(names) or len(set(cfg[group].values())) != len(names):
            raise ValueError("Missing or repeated pinned image")
        for image in cfg[group].values():
            if not re.fullmatch(r"[a-z0-9._:/-]+@sha256:[a-f0-9]{64}", image):
                raise ValueError("Every image requires an immutable digest")
    installation = cfg["installation"]
    if set(installation) - {
        "automatic",
        "git_auto_push",
        "legacy",
        "prepare",
        "disabled",
        "paused",
        "launch_hold",
        "providers",
        "adopt",
        "owner",
        "writers",
    }:
        raise ValueError("Unexpected installation fields")
    if (
        type(installation.get("automatic")) is not bool
        or type(installation.get("paused")) is not bool
    ):
        raise ValueError("Choose deployment stage explicitly")
    if type(installation.get("git_auto_push", False)) is not bool:
        raise ValueError("installation.git_auto_push must be a boolean")
    for group in ("legacy", "prepare", "disabled"):
        for context in installation.get(group, []):
            if context == "briefing" or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", context):
                raise ValueError("Unexpected context identifier")
    if installation.get("automatic") and installation.get("legacy"):
        raise ValueError("Close the transition before automatic enrollment")
    writers = installation.get("writers", 0)
    if type(writers) is not int or writers not in range(65):
        raise ValueError("Invalid checkpoint store count")
    if writers and (
        not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", installation["owner"])
        or cfg["git"]["owner"] != installation["owner"]
        or not re.fullmatch(r"https://[a-zA-Z0-9.-]+", cfg["git"]["origin"])
    ):
        raise ValueError("Check Git installation")
    if not re.fullmatch("[a-z][a-z0-9-]{0,20}", cfg.get("cohort", "fleet1")):
        raise ValueError("Invalid identity cohort")
    if "gateway" in cfg:
        import gateway_cluster

        gateway_cluster.validate(cfg["gateway"], allow_backends_only=True)
        if cfg["gateway"]["image"] in (*cfg["images"].values(),*cfg["owners"].values(),cfg["pilot_image"]):
            raise ValueError("A separate desktop image is required")
    return cfg


def workspace_template(cfg):
    """No client-supplied values are interpolated into manifests."""
    objects = [r.namespace("unused"), *r.runtime(dict(cfg, workspace=BASE_ID),storage=cfg.get("storage",r.CLASS))]
    resources = {}
    for obj in objects:
        if obj["kind"] in ("RoleBinding", "Role"):
            continue
        meta = obj["metadata"]
        meta.pop("namespace", None)
        if obj["kind"] == "Namespace":
            key = "namespace"
            meta.pop("name")
        else:
            key = (
                {"workspace": "account"}[meta["name"]]
                if obj["kind"] == "ServiceAccount"
                else ("quota" if obj["kind"] == "ResourceQuota" else meta["name"])
            )
        resources[key] = obj
    for key, role in ROLES.items():
        resources[key] = r.resource(
            "RoleBinding",
            None,
            "session-" + key,
            r.RBAC,
            roleRef={"kind": "ClusterRole", "apiGroup": GROUP, "name": role},
            subjects=[{"kind": "ServiceAccount", "namespace": CONTROL, "name": "manager"}],
        )
    return {"node": cfg["node"], "template": 1, "resources": resources}


def admission_pair(name, group, kinds, rules, condition, operations=("CREATE",)):
    spec = dict(
        failurePolicy="Fail",
        matchConstraints=dict(
            resourceRules=[
                dict(
                    apiGroups=[group],
                    apiVersions=["v1"],
                    operations=list(operations),
                    resources=kinds,
                )
            ]
        ),
        matchConditions=[dict(name="scope", expression=condition)],
        validations=[dict(expression=expr, message=msg) for expr, msg in rules],
    )
    return [
        r.resource("ValidatingAdmissionPolicy", None, name, r.ADMISSION, spec=spec),
        r.resource(
            "ValidatingAdmissionPolicyBinding",
            None,
            name,
            r.ADMISSION,
            spec={"policyName": name, "validationActions": ["Deny"]},
        ),
    ]


def j(data):
    return json.dumps(data, separators=(",", ":"))


def network_rule(expected):
    # Kubernetes omits zero-length ingress and egress arrays on read.
    # Compare every allowed selector, CIDR, protocol and port explicitly.
    def check(field, value):
        if field.endswith(".matchLabels") or not isinstance(value, (list, dict)):
            return [field + "==" + j(value)]
        if isinstance(value, list):
            if not value:
                return ["(!has(" + field + ") || " + field + ".size()==0)"]
            return [field + ".size()==" + str(len(value))] + [
                rule for i, item in enumerate(value) for rule in check(field + f"[{i}]", item)
            ]
        if field.endswith("Selector"):
            options = ("matchExpressions", "matchLabels")
        elif field.endswith("spec"):
            options = ("ingress", "egress")
        elif ".ports[" in field:
            options = ("endPort",)
        elif field.endswith("ipBlock"):
            options = ()
        elif ".to[" in field:
            options = ("ipBlock", "podSelector", "namespaceSelector")
        else:
            options = ("ports", "to")
        absent = ["!has(" + field + "." + k + ")" for k in options if k not in value]
        return absent + [rule for k, x in value.items() for rule in check(field + "." + k, x)]

    return " && ".join(check("object.spec", expected))


def admission(cfg):
    # RBAC cannot limit top-level create by object name. The actor match
    # applies in *every* namespace, including unlabelled namespaces.
    scope = f"request.userInfo.username=={j(ACTOR)}"
    labels = "object.metadata.labels"
    trusted = f'{labels}[{j(MANAGED)}]=="session"'
    workspace = f"{labels}[{j(LABEL)}]"
    nslabels = "namespaceObject.metadata.labels"
    identity = f"{nslabels}[{j(LABEL)}]"
    name_check = (
        f"{workspace}.matches({j(UUID_RE)}) && {workspace}!='00000000-0000-0000-0000-000000000000' "
        f"&& object.metadata.name=='mra-ws-'+{workspace}.replace('-','')"
    )
    meta = (
        "!has(object.metadata.ownerReferences) && (!has(object.metadata.finalizers) || (request.resource.resource=='persistentvolumeclaims' && object.metadata.finalizers==['kubernetes.io/pvc-protection'])) "
        "&& !has(object.metadata.generateName) && !has(object.metadata.annotations)"
    )
    reserved = (
        f"object.metadata.name.startsWith('mra-ws-') || "
        f"(has({labels}) && ({j(MANAGED)} in {labels} || {j(LABEL)} in {labels}))"
    )
    updated = reserved.replace("object.", "oldObject.")
    security = " && ".join(
        f"{labels}['pod-security.kubernetes.io/{s}']=='restricted'"
        for s in ("audit", "warn", "enforce")
    )
    # Initial adoption is an explicit, drained operator step before guards
    # are installed. Afterwards the namespace identity is immutable.
    namespace_rules = [
        (
            f"request.operation!='CREATE' || ({scope} && {meta} && {labels}.size()==6)",
            "Only the provisioner can create a reserved workspace",
        ),
        (
            f"{trusted} && {name_check} && {security}",
            "Require UUID ownership and restricted Pod Security",
        ),
        (
            f"request.operation!='UPDATE' || (oldObject.metadata.labels[{j(LABEL)}]=={workspace} "
            f"&& oldObject.metadata.labels[{j(MANAGED)}]=='session')",
            "Workspace identity is immutable",
        ),
    ]
    items = admission_pair(
        "mra-session-namespace",
        "",
        ["namespaces"],
        namespace_rules,
        f"{scope} || {reserved} || (request.operation=='UPDATE' && ({updated}))",
        ("CREATE", "UPDATE"),
    )
    common = [
        (
            f"{trusted} && {labels}.size()==2 && {workspace}=={identity} && "
            f"{nslabels}[{j(MANAGED)}]=='session' && request.namespace=='mra-ws-'+{workspace}.replace('-','')"
            f" && {workspace}.matches({j(UUID_RE)}) && {meta}",
            "Require the managed namespace and its immutable ID",
        )
    ]
    expected = workspace_template(cfg)["resources"]
    name = "object.metadata.name"
    # Quantity maps are omitted by the structural OpenAPI type checker on
    # Kubernetes 1.36. Compare their complete, serialized CEL values.
    cases = {
        "account": (
            "",
            "serviceaccounts",
            f"{name}=='workspace' && object.automountServiceAccountToken==false "
            "&& !has(object.imagePullSecrets) && !has(object.secrets)",
        ),
        "quota": (
            "",
            "resourcequotas",
            f"{name}=='one-writer' && dyn(object.spec).hard=={j(expected['quota']['spec']['hard'])} && !has(object.spec.scopes) && !has(object.spec.scopeSelector)",
        ),
        "volumes": (
            "",
            "persistentvolumeclaims",
            f"{name} in ['workspace','codex-history','vibe-history'] && "
            f"object.spec.storageClassName=={j(cfg.get('storage',r.CLASS))} && object.spec.accessModes==['ReadWriteOnce'] && "
            "object.spec.volumeMode=='Filesystem' && !has(object.spec.volumeName) && "
            "!has(object.spec.dataSource) && !has(object.spec.dataSourceRef) && !has(object.spec.selector) && "
            "!has(object.spec.volumeAttributesClassName) && !has(dyn(object.spec.resources).limits) && "
            "dyn(object.spec.resources).requests.size()==1 && dyn(object.spec.resources).requests['storage']=="
            f"({name}=='workspace'?'2Gi':'1Gi')",
        ),
        "binding": (
            GROUP,
            "rolebindings",
            "object.subjects.size()==1 && object.subjects[0].kind=='ServiceAccount' && "
            f"object.subjects[0].namespace=={j(CONTROL)} && object.subjects[0].name=='manager' && "
            "(!has(object.subjects[0].apiGroup)||object.subjects[0].apiGroup=='') && "
            f"object.roleRef.kind=='ClusterRole' && object.roleRef.apiGroup=={j(GROUP)} && "
            "("
            + " || ".join(
                f"({name}=='session-{k}' && object.roleRef.name=={j(role)})"
                for k, role in ROLES.items()
            )
            + ")",
        ),
        "network": (
            NET,
            "networkpolicies",
            "("
            + " || ".join(
                f"({name}=={j(k)} && {network_rule(expected[k]['spec'])})"
                for k in ("isolation", "codex", "vibe")
            )
            + ")",
        ),
    }
    for key, (group, kind, validation) in cases.items():
        items.extend(
            admission_pair(
                "mra-session-" + key,
                group,
                [kind],
                [
                    *common,
                    (validation, "Only the fixed workspace " + key + " template is permitted"),
                ],
                scope,
            )
        )
    # Reuse the full Pod guard, with no age deadline. Cover a misbound
    # manager as well as privileged attempts in a managed namespace.
    policy, binding = r.admission(dict(cfg, workspace=BASE_ID))
    name = "mra-session-terminal"
    policy["metadata"]["name"] = binding["metadata"]["name"] = binding["spec"]["policyName"] = name
    binding["spec"].pop("matchResources")
    spec = policy["spec"]
    spec["matchConstraints"].pop("namespaceSelector")
    for clause in spec["validations"]:
        clause["expression"]=clause["expression"].replace("!has(variables.p.nodeSelector)",
            "variables.p.nodeSelector=="+j({"kubernetes.io/hostname":cfg["node"]}))
    archive = cfg.get("archive_operator")
    creator = "request.userInfo.username=="+j(MANAGER)
    if archive:
        # The offline volume Pod has no provider, access to the Internet or
        # service credentials. Only the recorded human operator may create it.
        # Ordinary session Pods still require the manager on every creation.
        creator = f"(variables.archive ? request.userInfo.username=={j(archive)} : ({creator}))"
        if archive in (MANAGER, ACTOR) or archive.startswith("system:serviceaccount:"):
            raise ValueError("A controller cannot serve as volume operator")
    spec["matchConditions"] = [
        dict(
            name="scope",
            expression=f"request.userInfo.username=={j(MANAGER)} || request.namespace.startsWith('mra-ws-')",
        )
    ]
    spec["validations"].append(
        dict(
            expression=f"request.namespace=='mra-ws-'+{identity}.replace('-','') && "
            f"{nslabels}[{j(MANAGED)}]=='session' && (request.operation!='CREATE' || "
            f"{creator})",
            message="Only the manager may create a workspace Pod",
        )
    )
    return [*items, policy, binding]


def rbac(cfg):
    def rule(group, resources, verbs, names=()):
        return dict(
            apiGroups=[group],
            resources=resources,
            verbs=verbs,
            **({"resourceNames": list(names)} if names else {}),
        )

    cluster = [
        r.resource(
            "ClusterRole",
            None,
            ROLES["manager"],
            r.RBAC,
            rules=[
                rule("", ["pods"], ["get", "list", "create", "delete"]),
                rule("", ["pods/exec"], ["get", "create"]),
            ],
        ),
        r.resource(
            "ClusterRole",
            None,
            ROLES["observer"],
            r.RBAC,
            rules=[
                rule(
                    "",
                    ["persistentvolumeclaims"],
                    ["get"],
                    ["workspace", "codex-history", "vibe-history"],
                )
            ],
        ),
        r.resource("ServiceAccount", CONTROL, "provisioner", automountServiceAccountToken=False),
    ]
    discovery = [rule("", ["namespaces"], ["get"]), rule("", ["nodes"], ["get"], [cfg["node"]])]
    provision = [
        *discovery,
        rule("", ["namespaces"], ["create"]),
        rule(GROUP, ["clusterroles"], ["bind"], ROLES.values()),
    ]
    for group, kind, names in [
        ("", "serviceaccounts", ["workspace"]),
        ("", "resourcequotas", ["one-writer"]),
        ("", "persistentvolumeclaims", ["workspace", "codex-history", "vibe-history"]),
        (NET, "networkpolicies", ["isolation", "codex", "vibe"]),
        (GROUP, "rolebindings", ["session-observer", "session-manager"]),
    ]:
        provision.extend([rule(group, [kind], ["create"]), rule(group, [kind], ["get"], names)])
    for account, rules in [("manager", discovery), ("provisioner", provision)]:
        name = "mrassistant-session-" + account + "-cluster"
        cluster.extend(
            [
                r.resource("ClusterRole", None, name, r.RBAC, rules=rules),
                r.resource(
                    "ClusterRoleBinding",
                    None,
                    name,
                    r.RBAC,
                    roleRef={"kind": "ClusterRole", "apiGroup": GROUP, "name": name},
                    subjects=[{"kind": "ServiceAccount", "namespace": CONTROL, "name": account}],
                ),
            ]
        )
    return cluster


def controller(cfg, replicas=1):
    items = r.control(dict(cfg, workspace=BASE_ID), replicas)
    for i, obj in enumerate(items):
        if obj["kind"]=="Deployment" and obj["metadata"]["name"]==r.MANAGER:
            (items[i],) = r.desktop(cfg,"manager",obj)
        if obj["kind"] == "ConfigMap":
            obj["data"]["manager.json"] = json.dumps(
                dict(
                    version=2,
                    node=cfg["node"],
                    images={k: cfg["images"][k] for k in cfg["owners"]},
                )
            )
    name = "sessions-provisioner"
    network = r.manager_egress(cfg)
    network[1] = r.peers(r.connect(r.STATE, "mrassistant-pilot"))
    return [
        *items,
        r.resource(
            "ConfigMap",
            CONTROL,
            name,
            data={"provisioner.json": json.dumps(workspace_template(cfg))},
        ),
        r.policy(CONTROL, name, name, egress=network),
        r.deployment(
            CONTROL,
            name,
            cfg["images"]["control"],
            "provisioner",
            [
                ("tls", "/run/service", r.secret(name)),
                ("policy", "/run/policy", r.cfgfile(name)),
                r.tmp(),
            ],
            account="provisioner",
            replicas=replicas,
        ),
    ]


def session_peer(provider):
    return {
        "namespaceSelector": {"matchLabels": {MANAGED: "session"}},
        "podSelector": {"matchLabels": {"app": r.APP, "provider": provider}},
    }


def owners(cfg, replicas=1):
    objects = r.owners(dict(cfg, workspace=BASE_ID), replicas)
    for obj in objects:
        if obj["kind"] == "NetworkPolicy":
            provider = obj["metadata"]["name"].removeprefix("owner-")
            obj["spec"]["ingress"] = [
                r.incoming(r.connect(CONTROL, r.MANAGER), session_peer(provider))
            ]
    return objects


def coordinator(cfg):
    actors = [
        r.connect(CONTROL, r.MANAGER),
        r.connect(CONTROL, "sessions-provisioner"),
        *(r.connect(r.AUTH,"owner-"+p) for p in cfg["owners"]),
        *(session_peer(p) for p in cfg["owners"]),
    ]
    if cfg["installation"].get("writers"):
        actors.append(r.connect(CONTROL, "sessions-git-setup"))
        actors.append(r.connect(CONTROL, {"mrassistant.io/component": "git"}))
    policy = {"version": 2, "capacity": cfg["capacity"], "installation": cfg["installation"]}
    return [
        r.service(r.STATE, "context-coordinator", "mrassistant-pilot"),
        r.policy(
            r.STATE, "context-coordinator", "mrassistant-pilot", ingress=[r.incoming(*actors)]
        ),
        r.resource(
            "ConfigMap",
            r.STATE,
            "session-policy",
            data={"policy.json": json.dumps(policy, sort_keys=True)},
        ),
    ]


def slots(cfg):
    return [f"writer-{i:02}" for i in range(cfg["installation"].get("writers", 0))]


def store(writer):
    # The first slot retains the existing trial's trusted, unpublished history.
    return "sessions-git" if writer == "writer-00" else "sessions-" + writer


def git(cfg, replicas=1):
    if not slots(cfg):
        return []
    origin = cfg["git"]["origin"]
    setup = "sessions-git-setup"
    gateway = str(ipaddress.IPv4Address(cfg["git_gateway_ipv4"]))

    def rule(ports):
        return {
            "to": [{"ipBlock": {"cidr": str(ipaddress.IPv4Address(ip)) + "/32"}} for ip in ports],
            "ports": r.ports(*sorted(set(ports.values()))),
        }

    def policy(name, addresses):
        return r.policy(
            CONTROL,
            name,
            name,
            egress=[r.peers(r.connect(r.STATE, "mrassistant-pilot")), r.dns(), rule(addresses)],
        )

    def host(app):
        spec = app["spec"]["template"]["spec"]
        spec["hostAliases"] = [{"ip": gateway, "hostnames": [origin.removeprefix("https://")]}]
        return app

    items = [
        r.resource(
            "ConfigMap",
            CONTROL,
            setup,
            data={"config.json": json.dumps(dict(cfg["git"], version=2))},
        ),
        policy(setup, {cfg["git_ingress_ipv4"]: 443, gateway: 443}),
        host(
            r.deployment(
                CONTROL,
                setup,
                cfg["images"]["control"],
                "git-setup",
                [
                    ("config", "/run/git", r.cfgfile(setup)),
                    ("tls", "/run/service", r.secret(setup)),
                    ("owner", "/run/owner", r.secret("sessions-repo-owner")),
                    r.tmp(),
                ],
                replicas=replicas,
            )
        ),
    ]
    options = "sessions-deploy-target"
    ssh = cfg["git_ssh"]
    if not re.fullmatch(r"ssh-ed25519 [0-9a-zA-Z+/]{68}", ssh["host_key"]) or ssh[
        "port"
    ] not in range(1, 65536):
        raise ValueError("Pin the Gitea SSH host key and port")
    settings = dict(
        version=2,
        owner=cfg["git"]["owner"],
        host=origin.removeprefix("https://"),
        port=ssh["port"],
        host_key=ssh["host_key"],
    )
    items.append(
        r.resource("ConfigMap", CONTROL, options, data={"config.json": json.dumps(settings)})
    )
    for role in slots(cfg):
        name = "sessions-" + role
        volume = store(role)
        app = host(
            r.deployment(
                CONTROL,
                name,
                cfg["images"]["control"],
                "git",
                [
                    ("store", "/store", r.disk(volume)),
                    ("config", "/run/git", r.cfgfile(options)),
                    ("tls", "/run/service", r.secret(name)),
                    r.tmp(),
                ],
                uid=61142,
                replicas=replicas,
            )
        )
        template = app["spec"]["template"]
        template["metadata"]["labels"]["mrassistant.io/component"] = "git"
        template["spec"]["containers"][0]["resources"] = {
            "requests": {"cpu": "3m", "memory": "32Mi"},
            "limits": {"cpu": "500m", "memory": "256Mi"},
        }
        items.extend(
            [
                r.pvc(CONTROL, volume, "2Gi"),
                policy(name, {ssh["ipv4"]: 22, gateway: ssh["port"]}),
                app,
            ]
        )
    return items


def version(objects, cfg):
    """Use a single secret cohort and immutable, content-addressed ConfigMaps."""
    import hashlib

    configs = {}
    for obj in objects:
        if obj["kind"] != "ConfigMap":
            continue
        meta = obj["metadata"]
        original = meta["name"]
        suffix = hashlib.sha256(json.dumps(obj["data"], sort_keys=True).encode()).hexdigest()[:12]
        meta["name"] = original + "-" + suffix
        configs[original] = meta["name"]
        obj["immutable"] = True
    for obj in objects:
        if obj["kind"] != "Deployment":
            continue
        for volume in obj["spec"]["template"]["spec"]["volumes"]:
            if "configMap" in volume:
                source = volume["configMap"]
                source["name"] = configs.get(source["name"], source["name"])
            if "secret" in volume:
                source = volume["secret"]
                key = source["secretName"]
                if key.startswith("sessions-") and key != "sessions-repo-owner":
                    source["secretName"] = key + "-" + cfg["cohort"]
    return objects


def render(cfg, group, replicas=1):
    validate(cfg)
    if group in ("gateway-security","gateway","gateway-allow"):
        import gateway_cluster as gw

        if "gateway" not in cfg:
            raise ValueError("Supply the reviewed gateway release configuration")
        site=cfg["gateway"]
        if group=="gateway-security":
            return gw.security(site)
        if group=="gateway-allow":
            return [gw.grant(site)]
        return gw.edge(site,replicas)
    if group == "bootstrap":
        objects = [
            x
            for x in r.infrastructure(dict(cfg, workspace=BASE_ID))
            if x["metadata"]["name"] != r.workspace(dict(cfg, workspace=BASE_ID))
        ]
    elif group == "admission":
        objects = admission(cfg)
    elif group == "rbac":
        objects = rbac(cfg)
    elif group == "control":
        objects = controller(cfg, replicas)
    elif group == "owners":
        objects = owners(cfg, replicas)
    elif group == "git":
        objects = git(cfg, replicas)
    elif group == "coordinator":
        objects = coordinator(cfg)
    else:
        raise ValueError("Unknown group")
    return version(objects, cfg)
