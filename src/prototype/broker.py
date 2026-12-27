"""Local FIFO bridge used for Todoist compatibility tests."""

import argparse
import json
import os
import re
import socket
import sys
import time
import uuid
from datetime import date
from pathlib import Path
from urllib.parse import urlencode


# Never put tokens, other projects or provider error bodies on stdout/stderr.
class Cooldown(Exception):
    def __init__(self, response):
        delay = re.search(r"\bretry in (\d+)s", str(response))
        self.seconds = int(delay[1]) if delay else 900
        super().__init__("Todoist cooldown")


def valid_deadline(value):
    if not isinstance(value, dict) or set(value) != {"date"}:
        return False
    try:
        return date.fromisoformat(value["date"]).isoformat() == value["date"]
    except (TypeError, ValueError):
        return False


def exchange(config, request):
    root = Path(config.get("broker_dir", Path.home() / "data/mrassistant"))
    context = config["context"]
    if not re.fullmatch(r"[a-z0-9_-]{1,64}", context):
        raise ValueError("Invalid source context")
    token = json.loads((root / "contexts" / context / "todoist.json").read_text())[
        "token"
    ]

    def call(resource, form=None):
        data = urlencode(form).encode() if form is not None else b""
        header = {
            "context": context,
            "method": "POST" if data else "GET",
            "url": "https://api.todoist.com/api/v1/" + resource,
            "token": token,
            "headers": ["Content-Type: application/x-www-form-urlencoded"]
            if data
            else [],
            "body_len": len(data) if data else None,
            "user_id_only": resource == "user",
        }
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(75)
            conn.connect(str(root / ".todoist-api/broker.sock"))
            conn.sendall(json.dumps(header).encode() + b"\n" + data)
            with conn.makefile("rb") as reader:
                reply = json.loads(reader.readline(65536))
                if "Ok" not in reply:
                    status = reply.get("Http", {}).get("status")
                    if status == 429 or re.search("rate limited|HTTP 429", str(reply)):
                        raise Cooldown(reply)
                    raise ValueError("Todoist request failed")
                length = reply["Ok"]
                if not 0 <= length <= 64 * 1024 * 1024:
                    raise ValueError("Unexpected broker reply size")
                response = reader.read(length)
                if len(response) != length:
                    raise ValueError("Incomplete broker reply")
                return json.loads(response)

    op = request["op"]
    account = call("user")["id"]
    if op == "identity":
        return {"account_id": account}
    if account != config["account_id"]:
        raise ValueError("Todoist account changed")
    name = "mrassistant prototype " + str(uuid.UUID(config["provision_id"]))[:8]
    project = config.get("project_id")
    if op == "create_project" and not project:
        marker = config["provision_id"]
        if not 0 <= time.time() - config["created_at"] < 13 * 86400:
            raise ValueError("Provisioning receipt expired")
        cmd = {
            "type": "project_add",
            "uuid": marker,
            "temp_id": marker,
            "args": {"name": name},
        }
        response = call("sync", {"commands": json.dumps([cmd])})
        if response["sync_status"].get(marker) != "ok":
            raise ValueError("Project creation was not confirmed")
        project = response["temp_id_mapping"][marker]
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", project):
        raise ValueError("Invalid project ID")

    def verify_project(snapshot, required):
        matches = [p for p in snapshot["projects"] if p["id"] == project]
        if not matches and not required:
            return
        info = matches[0] if len(matches) == 1 else {}
        if (
            info.get("name") != name
            or info.get("shared", info.get("is_shared")) is not False
            or info.get("workspace_id")
            or info.get("is_archived")
            or info.get("archived")
            or info.get("is_deleted")
            or info.get("is_inbox_project")
            or info.get("inbox_project")
            or info.get("parent_id")
        ):
            raise ValueError("Refusing non-private or incorrect prototype project")

    if op in ("create_project", "create", "audit"):
        # A project-only Sync read verifies the exact target before writes.
        # Avoid per-project and per-task REST reads on the shared account.
        types = ["projects", "items"] if op == "audit" else ["projects"]
        snapshot = call(
            "sync", {"sync_token": "*", "resource_types": json.dumps(types)}
        )
        verify_project(snapshot, required=True)
        if op == "audit":
            active = [
                t
                for t in snapshot["items"]
                if t.get("project_id") == project
                and not t.get("checked")
                and not t.get("is_deleted")
            ]
            return {
                "private": True,
                "name": name,
                "open_tasks": len(active),
                "pilot_ids": [
                    t["id"] for t in active if re.match(r"^PILOT-\d+ · ", t["content"])
                ],
            }
        if op != "create":
            return {"project_id": project, "name": name, "private": True}
    if op == "create":
        commands = request["commands"]
        if not 1 <= len(commands) <= 100:
            raise ValueError("Invalid command count")
        for cmd in commands:
            args = cmd["args"]
            if (
                cmd["type"] != "item_add"
                or set(cmd) != {"type", "uuid", "temp_id", "args"}
                or cmd["uuid"] != cmd["temp_id"]
                or str(uuid.UUID(cmd["uuid"])) != cmd["uuid"]
                or set(args) - {"deadline"}
                != {"project_id", "content", "description", "priority"}
                or ("deadline" in args and not valid_deadline(args["deadline"]))
                or args["project_id"] != project
                or not re.match(r"^PILOT-\d+ · ", args["content"])
            ):
                raise ValueError("Refusing a non-pilot write")
        response = call("sync", {"commands": json.dumps(commands)})
        keys = {cmd["uuid"] for cmd in commands}
        return {
            "sync_status": {
                k: v if v == "ok" else {"http_code": v.get("http_code")}
                for k, v in response["sync_status"].items()
                if k in keys
            },
            "temp_id_mapping": {
                k: v
                for k, v in response.get("temp_id_mapping", {}).items()
                if k in keys
            },
        }
    if op != "pull":
        raise ValueError("Unknown broker operation")
    ids = set(request["ids"])
    response = call(
        "sync",
        {"sync_token": request["cursor"], "resource_types": '["projects","items"]'},
    )
    verify_project(
        response, required=request["cursor"] == "*" or response.get("full_sync")
    )
    if (
        request["cursor"] == "*"
        and not ids
        and any(
            row.get("project_id") == project
            and not row.get("is_deleted")
            and re.match(r"^PILOT-\d+ · ", row.get("content", ""))
            for row in response["items"]
        )
    ):
        # A previous dispatch always establishes the cursor before sending.
        # An empty database must not republish another installation's issues.
        return {"error": "existing_pilot_tasks"}
    items = []
    for row in response["items"]:
        if row["id"] not in ids:
            continue
        if row.get("project_id") != project or row.get("is_deleted"):
            items.append({"id": row["id"], "unavailable": True})
        else:
            items.append(
                {
                    key: row.get(key)
                    for key in (
                        "id",
                        "project_id",
                        "content",
                        "checked",
                        "completed_at",
                        "priority",
                        "due",
                        "deadline",
                    )
                }
            )
    return {
        "sync_token": response["sync_token"],
        "full_sync": response.get("full_sync"),
        "items": items,
    }


def handle(data):
    try:
        return exchange(data["config"], data["request"])
    except Cooldown as exc:
        return {"error": "cooldown", "retry_after_seconds": exc.seconds}
    except Exception as exc:  # noqa: BLE001
        # Only pass a coarse failure class, even when a provider sends sensitive text.
        if str(exc) == "Refusing non-private or incorrect prototype project":
            return {"error": "private_project_required"}
        elif str(exc) == "Todoist account changed":
            return {"error": "account_changed"}
        else:
            return {"error": "broker_request_failed"}


def relay(config, request):
    if "host" in config or not Path(config["broker_dir"]).is_absolute():
        raise ValueError("Expected a local test broker")
    return handle({"config": config, "request": request})


def checked(config, operation):
    report = relay(config, {"op": operation})
    if report.get("error") == "cooldown":
        sys.exit(
            f"Todoist cooldown. Retry in {report.get('retry_after_seconds', 900)} seconds."
        )
    if report.get("error"):
        sys.exit(f"Pilot {operation} failed ({report['error']})")
    return report


def provision():
    parser = argparse.ArgumentParser(
        description="Provision one private project for the synthetic pilot"
    )
    parser.add_argument(
        "--broker-dir", required=True, help="Local broker's service root"
    )
    parser.add_argument(
        "--context", required=True, help="Account source context on the broker host"
    )
    parser.add_argument(
        "--output", type=Path, required=True, help="Non-secret project binding file"
    )
    args = parser.parse_args()
    source = {
        "context": args.context,
        "broker_dir": str(Path(args.broker_dir).resolve()),
    }
    if not args.output.exists():
        identity = checked(source, "identity")
        config = dict(
            source,
            account_id=identity["account_id"],
            provision_id=str(uuid.uuid4()),
            created_at=int(time.time()),
        )
        # Persist the command identity before any external write.
        with os.fdopen(
            os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w"
        ) as f:
            json.dump(config, f)
            f.flush()
            os.fsync(f.fileno())
    config = json.loads(args.output.read_text())
    if any(config.get(k) != v for k, v in source.items()):
        sys.exit("Source changed. Keep the existing binding intact.")
    info = checked(config, "create_project")
    if "project_id" not in config:
        config["project_id"] = info["project_id"]
        import tempfile

        with tempfile.NamedTemporaryFile(
            mode="w", dir=args.output.parent, delete=False
        ) as f:
            json.dump(config, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name, args.output)
    print(json.dumps(info))


if __name__ == "__main__":
    try:
        if len(sys.argv) > 1 and sys.argv[1] == "relay":
            # The packaged Rust executable supplies the embedded source on stdin.
            payload = json.load(sys.stdin)
            print(json.dumps(relay(payload["config"], payload["request"])))
        elif len(sys.argv) == 3 and sys.argv[1] == "audit":
            report = checked(json.loads(Path(sys.argv[2]).read_text()), "audit")
            print(json.dumps(report))
        else:
            provision()
    except Exception as exc:  # noqa: BLE001
        sys.exit("Pilot broker unavailable (" + type(exc).__name__ + ")")
