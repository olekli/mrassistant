"""Install one private account adapter. Only an explicit preview can authorize export."""

import ipaddress
import json
import re
from pathlib import Path
from uuid import UUID

from connectors import dns, endpoints
from mail import hidden, resolve, save
from models import directory
from store import atomic, encode, need, obj
from workloads import APP, STATE, container, empty, env, exec_probe, gw, mount


def options(command):
    root = command("todoist", "Stage credentials, preview and operate the task mirror")
    sub = root.add_subparsers(dest="action", required=True)
    stage = sub.add_parser(
        "configure", help="Stage the credential for the next plan and apply"
    )
    stage.add_argument("--account-id", required=True, help="Expected Todoist user ID")
    stage.add_argument("--token-file", type=Path)
    sub.add_parser(
        "preview", help="Inspect an export without making changes"
    ).add_argument("--descriptions", action="store_true")
    sub.add_parser(
        "enable", help="Accept the reviewed export for all contexts"
    ).add_argument("--accept", required=True)
    sub.add_parser("status")
    sub.add_parser("pause")
    sub.add_parser("rebaseline")
    sub.add_parser("retry").add_argument("operation", type=UUID)


def verify(row):
    need(
        re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", row["account_id"]),
        "Check the Todoist user ID",
    )
    need(
        row["token"]
        and row["token"].isascii()
        and not any(c.isspace() for c in row["token"]),
        "Check the Todoist credential",
    )
    need(
        all(ipaddress.IPv4Address(ip).is_global for ip in row["addresses"]),
        "Use the public Todoist endpoint",
    )


def command(site, kube, a):
    if a.action == "configure":
        path = directory(site) / "todoist.json"
        existing = obj(path, {})
        need(
            existing.get("account_id", a.account_id) == a.account_id,
            "Refresh the original account only",
        )
        data = {
            "account_id": a.account_id,
            "addresses": resolve(site, "api.todoist.com", 443),
            "token": hidden(a.token_file, "Todoist API token"),
        }
        verify(data)
        atomic(path, data)
        site.s["todoist"] = "configured"
        print(
            "Staged one account. First activation requires a preview after deployment."
        )
        return save(site)
    need(
        site.s["todoist"] == "configured",
        "First stage the Todoist credential and apply the reviewed deployment",
    )
    args = [a.action]
    if a.action == "preview" and a.descriptions:
        args.append("--descriptions")
    elif a.action == "enable":
        need(
            re.fullmatch("[0-9a-f]{64}", a.accept),
            "Use the approval from a fresh preview",
        )
        args.append(a.accept)
    elif a.action == "retry":
        args.append(str(a.operation))
    result = kube.cmd(
        "exec",
        "-n",
        STATE,
        "deployment/" + APP,
        "-c",
        "state",
        "--",
        "mrassistant",
        "prototype",
        "--dir",
        "/runtime/home",
        "todoist",
        *args,
        quiet=True,
        timeout=100,
    )
    need(
        result.returncode == 0,
        "Todoist request failed. Check status and the deployed credential, then use a fresh preview if needed.",
    )
    print(json.dumps(json.loads(result.stdout), indent=2))


def attach(w, control):
    if w.site.s["todoist"] != "configured":
        return
    row = obj(directory(w.site) / "todoist.json")
    verify(row)
    w.secret(
        "todoist",
        {"credential.json": encode({key: row[key] for key in ("account_id", "token")})},
    )
    w.volume("todoist-socket", empty("1Mi", True))
    path = "/todoist/adapter.sock"
    c = container(
        w.site,
        "todoist",
        "application",
        ["python3", "-IBu", "/opt/pilot/examples/pilot/todoist.py"],
        ["--socket", path, "--credential", "/run/todoist/credential.json"],
        memory=384,
        readinessProbe=exec_probe("test", "-S", path),
    )
    mount(c, "todoist", "/run/todoist", True)
    mount(c, "todoist-socket", "/todoist")
    mount(control, "todoist-socket", "/todoist", True)
    env(control, MRASSISTANT_TODOIST_SOCKET=path)
    w.run.append(c)
    w.objects.append(
        gw.policy(
            STATE, "todoist-sync", APP, egress=[dns(), endpoints(row["addresses"], 443)]
        )
    )
