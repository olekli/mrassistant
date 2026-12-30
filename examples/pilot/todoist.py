"""Private, single-account Todoist Sync v1 transport.

Only this process mounts the credential. The state service owns the durable
queue, cursor and budget. One request authorizes at most one HTTP attempt.
No reader, session, mail store or database is mounted in this container.
"""

import argparse
import datetime as dt
import email.utils
import hashlib
import json
import os
import re
import secrets
import socketserver
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from zoneinfo import ZoneInfo

MAX = 64 * 1024 * 1024
TYPES = ["projects", "sections", "items", "user", "user_plan_limits"]
SAFE_NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
FIELDS = {"content", "due", "deadline", "priority", "description"}
MARK = "[mrassistant]"


def require(condition):
    if not condition:
        raise ValueError("Invalid mirror operation")


def fingerprint(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def api(token, data):
    """Fixed origin and path. Never expose a credential to an HTTP redirect."""
    require(set(data) in ({"commands"}, {"sync_token", "resource_types"}))
    body = urllib.parse.urlencode(
        {
            k: v if k == "sync_token" else json.dumps(v, separators=(",", ":"))
            for k, v in data.items()
        }
    ).encode()
    request = urllib.request.Request(
        "https://api.todoist.com/api/v1/sync",
        data=body,
        headers={"Authorization": "Bearer " + token},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
    with opener.open(request, timeout=25) as result:
        raw = result.read(MAX + 1)
        require(len(raw) <= MAX)
        return json.loads(raw)


def retry_delay(value):
    if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
        return max(1, int(value))
    if isinstance(value, str):
        try:
            return max(
                1,
                int(email.utils.parsedate_to_datetime(value).timestamp() - time.time())
                + 1,
            )
        except (ValueError, TypeError, OverflowError):
            pass
    return 900


def private(p, uid):
    # Missing affirmative evidence, a team workspace, shared links, an
    # archived parent or any nesting all disqualify an outbound target.
    return (
        p.get("workspace_id") is None
        and p.get("creator_uid") == uid
        and p.get("role") == "CREATOR"
        and p.get("is_shared") is False
        and p.get("public_access") is False
        and p.get("access", {}).get("visibility") == "restricted"
        and p.get("is_deleted") is False
        and p.get("is_archived") is False
        and not any(
            p.get(k)
            for k in (
                "parent_id",
                "is_inbox_project",
                "inbox_project",
                "is_frozen",
                "shared",
                "is_link_sharing_enabled",
            )
        )
    )


def local_date(value):
    if value is None:
        return None
    date = value["date"]
    if len(date) == 10:
        return dt.date.fromisoformat(date).isoformat()
    instant = dt.datetime.fromisoformat(date)
    zone = value.get("timezone")
    if instant.tzinfo:
        zone = zone or "UTC"
        instant = instant.astimezone(ZoneInfo(zone)).replace(tzinfo=None)
    return instant.isoformat(timespec="seconds") + (" " + zone if zone else "")


def due_date(value):
    if value is None:
        return None
    date, _, zone = value.partition(" ")
    if len(date) == 10:
        require(not zone)
        return {"date": dt.date.fromisoformat(date).isoformat()}
    local = dt.datetime.fromisoformat(date)
    require(local.tzinfo is None)
    if not zone:
        return {"date": local.isoformat(timespec="seconds")}
    tz = ZoneInfo(zone)
    utc = local.replace(tzinfo=tz).astimezone(dt.UTC)
    require(utc.astimezone(tz).replace(tzinfo=None) == local)
    return {"date": utc.strftime("%Y-%m-%dT%H:%M:%SZ"), "timezone": zone}


def project_delta(p, uid, bound):
    row = {
        "personal": p.get("workspace_id") is None
        and not any(
            p.get(k)
            for k in ("is_archived", "is_deleted", "inbox_project", "is_inbox_project")
        )
    }
    if row["personal"] and p.get("name"):
        row["name_hash"] = fingerprint(p["name"])
    if p["id"] in bound:
        row["private"] = private(p, uid)
        if row["private"]:
            row["name"] = p["name"]
    return row


def child_delta(obj, managed, projects, item, descriptions):
    if obj.get("is_deleted") or obj.get("project_id") not in projects:
        return {"unavailable": True}
    row = {"project_id": obj["project_id"]}
    if not item:
        row["archived"] = bool(obj.get("is_archived") or obj.get("archived_at"))
        if managed and "name" in obj:
            row["name"] = obj["name"]
        return row
    for name in ("parent_id", "section_id"):
        if name in obj:
            row[name] = obj[name]
    if "checked" in obj or "completed_at" in obj:
        row["completed"] = bool(obj.get("checked") or obj.get("completed_at"))
    if not managed:
        return row
    # An omitted key in an incremental response is not a request to clear it.
    if "content" in obj:
        row["content"] = obj["content"]
    if "priority" in obj:
        row["priority"] = 5 - obj["priority"]
    if "due" in obj:
        row["recurring"] = bool((obj["due"] or {}).get("is_recurring"))
        row["scheduled"] = local_date(obj["due"])
    if "deadline" in obj:
        row["deadline"] = local_date(obj["deadline"])
    if descriptions and "description" in obj:
        row["description"] = obj["description"]
    if "updated_at" in obj:
        row["updated_at"] = obj["updated_at"]
    return row


class Transport:
    def __init__(self, token, uid, request=api):
        require(
            isinstance(token, str) and token and not any(c.isspace() for c in token)
        )
        require(isinstance(uid, str) and ID.fullmatch(uid))
        self.token, self.uid, self.request = token, uid, request
        self.account = fingerprint(uid)
        self.verified = False
        self.private_ids = set()
        self.ticket = None

    def projects(self, snapshot):
        if snapshot.get("full_sync"):
            self.private_ids.clear()
        for p in snapshot["projects"]:
            if private(p, self.uid):
                self.private_ids.add(p["id"])
            else:
                self.private_ids.discard(p["id"])

    def pull(self, req):
        self.ticket = None
        identity = req["op"] == "identify"
        cursor = "*" if identity else req["cursor"]
        require(self.verified or cursor == "*")
        response = self.request(
            self.token,
            {
                "sync_token": cursor,
                "resource_types": ["user", "projects"] if identity else TYPES,
            },
        )
        full = response.get("full_sync") is True
        require(cursor != "*" or full)
        if full or response.get("user"):
            if response["user"]["id"] != self.uid:
                self.verified = False
                return {"error": "account changed"}
            self.verified = True
        self.projects(response)
        if identity:
            return {"account": self.account}
        ids = req["projects"]
        projects = self.private_ids.intersection(ids)
        result = {
            "account": self.account,
            "cursor": response["sync_token"],
            "full": full,
            "projects": {
                p["id"]: project_delta(p, self.uid, ids) for p in response["projects"]
            },
            "blocked": sorted(set(ids) - projects),
        }
        limits = response.get("user_plan_limits", {}).get("current")
        if limits:
            result["limits"] = {
                "projects": limits["max_projects"],
                "sections": limits["max_sections"],
                "tasks": limits["max_tasks"],
                "deadlines": limits["deadlines"],
            }
        for kind in ("sections", "items"):
            linked = req[kind]
            rows = {}
            for obj in response[kind]:
                id_ = obj["id"]
                if id_ not in linked and obj.get("project_id") not in projects:
                    # An unrelated project contributes no task content.
                    # Retain a removal only if the previous tree included it.
                    if id_ in req["tracked"][kind]:
                        rows[id_] = {"unavailable": True}
                    continue
                try:
                    rows[id_] = child_delta(
                        obj,
                        id_ in linked,
                        projects,
                        kind == "items",
                        req["descriptions"],
                    )
                except (KeyError, TypeError, ValueError, OverflowError):
                    rows[id_] = {"unavailable": True}
            result[kind] = rows
        self.ticket = result["ticket"] = secrets.token_hex(24)
        self.expires = time.monotonic() + 55
        self.targets = projects
        self.contexts = set(req["contexts"])
        self.descriptions = req["descriptions"]
        self.bound = {}
        for kind in ("items", "sections"):
            self.bound[kind] = {}
            for key, project in req[kind].items():
                row = result[kind].get(key, {})
                if (
                    project in projects
                    and row.get("project_id", project) == project
                    and (not full or row)
                    and not any(
                        row.get(k) for k in ("archived", "recurring", "unavailable")
                    )
                ):
                    self.bound[kind][key] = project
        return result

    def command(self, c):
        kind = c["type"]
        addition = kind in {"project_add", "section_add", "item_add"}
        require(
            set(c)
            == (
                {"uuid", "type", "args", "temp_id"}
                if addition
                else {"uuid", "type", "args"}
            )
        )
        require(str(uuid.UUID(c["uuid"])) == c["uuid"])
        if addition:
            require(c["temp_id"] == c["uuid"])
        args = dict(c["args"])
        if kind in {"project_add", "project_update"}:
            require(set(args) == ({"name"} if addition else {"id", "name"}))
            require(args["name"] in self.contexts and SAFE_NAME.fullmatch(args["name"]))
            require(addition or args["id"] in self.targets)
        elif kind in {"section_add", "section_update"}:
            if addition:
                require(
                    set(args) == {"name", "project_id"}
                    and args["project_id"] in self.targets
                )
            else:
                require(
                    set(args) == {"name", "id"} and args["id"] in self.bound["sections"]
                )
            require(0 < len(args["name"]) <= 120)
        elif kind in {
            "item_add",
            "item_move",
            "item_update",
            "item_complete",
            "item_uncomplete",
        }:
            if addition:
                project = args["project_id"]
                require(
                    project in self.targets and {"content", "priority"} <= set(args)
                )
                require(set(args) <= FIELDS | {"parent_id", "section_id", "project_id"})
            else:
                project = self.bound["items"][args["id"]]
                if kind == "item_update":
                    require(1 < len(args) and set(args) <= FIELDS | {"id"})
                elif kind == "item_move":
                    require(
                        len(args) == 2
                        and set(args) <= {"id", "project_id", "parent_id", "section_id"}
                    )
                    require(args.get("project_id", project) == project)
                else:
                    require(set(args) == {"id"})
            if "parent_id" in args:
                require(self.bound["items"][args["parent_id"]] == project)
            if "section_id" in args:
                require(self.bound["sections"][args["section_id"]] == project)
            if "content" in args:
                require(
                    re.fullmatch(r"PILOT-[1-9][0-9]* · [^\r\n]{1,350}", args["content"])
                )
            if "priority" in args:
                require(args["priority"] in range(1, 5))
            if "description" in args:
                require(
                    self.descriptions
                    and MARK in args["description"]
                    and len(args["description"]) <= 16384
                )
            if "due" in args:
                args["due"] = due_date(args["due"])
            if args.get("deadline") is not None:
                args["deadline"] = {
                    "date": dt.date.fromisoformat(args["deadline"]).isoformat()
                }
        else:
            raise ValueError("Command outside mirror scope")
        return dict(c, args=args)

    def push(self, req):
        ticket, self.ticket = self.ticket, None
        require(ticket and ticket == req["ticket"] and time.monotonic() < self.expires)
        require(0 < len(req["commands"]) <= 100)
        commands = [self.command(c) for c in req["commands"]]
        result = self.request(self.token, {"commands": commands})
        statuses, mappings = {}, {}
        for c in commands:
            key = c["uuid"]
            status = result.get("sync_status", {}).get(key)
            if status == "ok":
                statuses[key] = "ok"
                remote = result.get("temp_id_mapping", {}).get(key)
                if remote and isinstance(remote, str) and ID.fullmatch(remote):
                    mappings[key] = remote
            elif isinstance(status, dict):
                delay = (status.get("error_extra") or {}).get(
                    "retry_after"
                ) or status.get("retry_after")
                statuses[key] = {
                    "http_code": status.get("http_code"),
                    "retry_after": retry_delay(delay),
                }
        return {
            "account": self.account,
            "sync_status": statuses,
            "temp_id_mapping": mappings,
        }

    def handle(self, request):
        try:
            op = request["op"]
            if op == "probe":
                return {"account": self.account, "verified": self.verified}
            require(request["account"] == self.account)
            if op in ("pull", "identify"):
                return self.pull(request)
            if op == "push":
                return self.push(request)
            return {"error": "operation refused"}
        except urllib.error.HTTPError as error:
            if error.code == 429:
                delay = error.headers.get("Retry-After")
                if not delay and error.fp is not None:
                    try:
                        payload = json.loads(error.read(8192))
                        delay = (payload.get("error_extra") or {}).get("retry_after")
                    except (ValueError, AttributeError, OSError):
                        delay = None
                return {"error": "rate limited", "retry_after": retry_delay(delay)}
            if error.code in (401, 403):
                return {"error": "authorization failed"}
            if (
                error.code in (400, 409, 410)
                and request.get("op") == "pull"
                and request.get("cursor") != "*"
            ):
                return {"error": "cursor rejected"}
            return {"error": "provider unavailable"}
        except Exception:  # noqa: BLE001
            # No exception may log provider text, the token or request fields.
            return {"error": "adapter request failed"}


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            self.connection.settimeout(35)
            line = self.rfile.readline(MAX + 1)
            require(len(line) <= MAX and line.endswith(b"\n"))
            response = self.server.transport.handle(json.loads(line))
            self.wfile.write(
                json.dumps(response, separators=(",", ":")).encode() + b"\n"
            )
        except (OSError, ValueError, RecursionError):
            # Close malformed frames without echoing any contents.
            return


def serve(path, transport):
    os.umask(0o077)
    if path.exists():
        require(stat.S_ISSOCK(path.lstat().st_mode))
        path.unlink()
    with socketserver.UnixStreamServer(str(path), Handler) as server:
        server.transport = transport
        server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--credential", type=Path, required=True)
    args = parser.parse_args()
    try:
        config = json.loads(args.credential.read_bytes())
        connection = Transport(config["token"], config["account_id"])
        serve(args.socket, connection)
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit(
            "Check Todoist credential and private adapter directory"
        ) from None
