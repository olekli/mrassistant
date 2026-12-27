"""Try synthetic Slack and email. Only an explicit --config file persists across runs."""

import json
import os
import re
import socketserver
import stat
import tempfile
import threading
from calendar import isleap
from contextlib import contextmanager
from copy import deepcopy
from datetime import date, datetime, timedelta
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

TODAY = date(2026, 12, 18)
MAIL = {
    "booking": "Room 204 is reserved for Tuesday. Please confirm the seating plan by noon.",
    "projector-mail": "The projector is ready for collection at the front desk.",
}


def message(mid, time, sender, subject, task=None, summary=""):
    sent = datetime.fromisoformat(f"{TODAY}T{time}:00+01:00")
    return {
        "id": mid,
        "fingerprint": mid,
        "thread": f"thread-{mid}",
        "route": "classified",
        "from": sender,
        "to": "Alex <alex@example.test>" if mid in MAIL else "",
        "cc": "",
        "date": format_datetime(sent),
        "timestamp": int(sent.timestamp()),
        "subject": subject,
        "summary": summary,
        "issue": task,
        "contexts": ["pilot"],
        "triage_contexts": [] if task else ["pilot"],
        "reviewed_contexts": ["pilot"] if task else [],
        "seen": bool(task),
        "reviewed": bool(task),
        "ignored": False,
        "revision": 1,
    }


CHANNELS = ("workshop", "programme")
DMS = ("leo", "mira")
SLACK_CHOICES = ["#workshop", "#programme", "#garden", "@leo", "@mira"]
MAX_CONFIG_BYTES = 2 * 1024 * 1024
PEOPLE = {"alex": "Alex", "leo": "Leo Park", "mira": "Mira Klein", "nora": "Nora Beck"}

# Conversation, post ID, parent ID, time, author and text. A DM conversation
# is identified by its other participant, even when the post is ours.
POSTS = [
    (
        "#workshop",
        "projector-slack",
        None,
        "08:44",
        "alex",
        "Can someone pick up the projector before we set up?",
    ),
    (
        "#workshop",
        "adapter",
        "projector-slack",
        "08:51",
        "leo",
        "I can collect it on my way in. Do we need an adapter?",
    ),
    ("#workshop", "mention", None, "09:05", "mira", "Could we move the workshop to the afternoon?"),
    ("#workshop", "speakers", "mention", "09:09", "nora", "That works for the speakers."),
    ("#workshop", "time", "mention", "09:12", "mira", "@Alex Can you confirm Tuesday at 14:00?"),
    (
        "leo",
        "dm",
        None,
        "09:25",
        "leo",
        "Do you have the spare key? The front desk closes at 13:00.",
    ),
    ("#programme", "reply", None, "09:26", "alex", "When do we need the final programme?"),
    ("#programme", "deadline", "reply", "09:42", "nora", "The print deadline is Monday at 11:00."),
    ("#workshop", "coffee", None, "09:45", "mira", "Coffee is ready in the lobby."),
    (
        "#workshop",
        "chairs",
        None,
        "09:47",
        "nora",
        "We are short on seats. Does anyone have extras?",
    ),
    ("#workshop", "seats", "chairs", "09:51", "leo", "I can bring six folding chairs."),
    ("mira", "mira-dm", None, "09:53", "mira", "Can I borrow your whiteboard markers?"),
    ("#programme", "own", None, "09:55", "alex", "I have sent the final programme to print."),
    ("#garden", "garden", None, "10:00", "leo", "The seedlings are ready to plant."),
]
CONVERSATIONS = {
    mid: chat if chat.startswith("#") else "@" + chat
    for chat, mid, parent, *_ in POSTS
    if not parent
}


def defaults(channels, dms):
    selected = ["#" + name.removeprefix("#") for name in channels] + ["@" + name for name in dms]
    contexts = {
        "pilot": {
            "description": "Workshop planning, equipment and room bookings.",
            "mail": ["office"],
            "calendars": ["team"],
            "slack": list(dict.fromkeys(selected)),
        },
        "studio": {"description": "Studio projects and shared resources."},
        "personal": {"description": "Private appointments and errands."},
    }
    mail = {
        "office": {
            "address": "alex@example.test",
            "imap_host": "imap.example.test",
            "smtp_host": "smtp.example.test",
            "credential_ref": "mail-office",
        }
    }
    calendars = {
        "team": {
            "username": "alex@example.test",
            "collection_url": "https://calendar.example.test/alex/team/",
            "credential_ref": "calendar-team",
        }
    }
    for context in contexts.values():
        for field in ("mail", "calendars", "slack"):
            context.setdefault(field, [])
    text = "# Local preview storage. Use :config in the reader to edit settings.\n"
    for group, sections in (("contexts", contexts), ("mail", mail), ("calendar", calendars)):
        for name, fields in sections.items():
            text += f"\n[{group}.{name}]\n"
            text += "".join(f"{key} = {json.dumps(value)}\n" for key, value in fields.items())
    return text, contexts, mail, calendars


def valid_host(host):
    return (
        isinstance(host, str)
        and len(host) <= 253
        and all(
            re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
            for label in host.split(".")
        )
    )


def valid_address(address):
    return (
        isinstance(address, str)
        and re.fullmatch(r"[\w.+%-]{1,64}@[^@]+", address)
        and valid_host(address.split("@")[1])
    )


def validate_account(group, name, account):
    label = f"[{group}.{name}]"
    choices = (
        {"address", "imap_host", "smtp_host", "imap_port", "smtp_port", "always_bcc"}
        if group == "mail"
        else {"username", "collection_url"}
    )
    if set(account) - choices - {"credential_ref"}:
        raise ValueError(f"Unknown field in {label}. Never include passwords or tokens.")
    if "credential_ref" in account:
        ref = account["credential_ref"]
        if not isinstance(ref, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", ref):
            raise ValueError(f"Use only a short credential reference in {label}.")
    if group == "mail":
        if not valid_address(account.get("address")):
            raise ValueError(f"Provide an email address in {label}.")
        if "always_bcc" in account and not valid_address(account["always_bcc"]):
            raise ValueError("Provide one plain email address for always_bcc.")
        if set(account) <= {"address", "always_bcc"}:
            return
        for protocol in ("imap", "smtp"):
            if (protocol == "imap" or "smtp_host" in account) and not valid_host(
                account.get(protocol + "_host")
            ):
                raise ValueError(f"Provide a valid {protocol}_host in {label}.")
            port = protocol + "_port"
            if port in account and (
                type(account[port]) is not int or not 1 <= account[port] <= 65535
            ):
                raise ValueError(f"Use a {protocol}_port between 1 and 65535 in {label}.")
    else:
        user = account.get("username")
        if not isinstance(user, str) or not user.strip() or not user.isprintable():
            raise ValueError(f"Provide a username in {label}.")
        raw = account.get("collection_url")
        try:
            url = urlsplit(raw if isinstance(raw, str) else "")
            valid = (
                url.scheme == "https"
                and valid_host(url.hostname)
                and url.username is None
                and not url.netloc.endswith(":")
                and url.port != 0
                and not re.search(r"[\s?#\\\x00-\x1f]", raw)
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError(
                f"Use an HTTPS collection_url without credentials or queries in {label}."
            )


def parse_config(text):
    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib
        except ImportError as error:
            raise ValueError("Editing contexts requires Python 3.11+ or tomli.") from error
    if not isinstance(text, str):
        raise TypeError("Expected TOML text.")
    if len(text.encode("utf-8")) > MAX_CONFIG_BYTES:
        raise ValueError("Keep the settings file within the editor's 2 MiB limit.")
    try:
        document = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, RecursionError) as error:
        location = re.search(r"line \d+, column \d+", str(error))
        where = f" at {location[0]}" if location else ""
        raise ValueError(f"Invalid TOML in context settings{where}.") from error
    if set(document) - {"contexts", "mail", "calendar"}:
        raise ValueError("Use [contexts.name], [mail.name] or [calendar.name] sections.")
    for group, sections in document.items():
        if not isinstance(sections, dict) or any(
            not isinstance(fields, dict) for fields in sections.values()
        ):
            raise ValueError(f"Use [{group}.name] sections.")
        for name, fields in sections.items():
            if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name):
                raise ValueError("Use lowercase IDs starting with a letter (max 32 characters).")
            if group != "contexts":
                validate_account(group, name, fields)
    contexts = document.get("contexts", {})
    # Sender-only entries can carry BCC preferences without generating sample mail.
    mail = {k: v for k, v in document.get("mail", {}).items() if "imap_host" in v}
    calendars = document.get("calendar", {})
    if not 1 <= len(contexts) <= 31:
        raise ValueError("Keep 1 to 31 contexts.")
    for name, context in contexts.items():
        if name == "briefing":
            raise ValueError("The ID 'briefing' is reserved for the global Briefing view.")
        if set(context) - {"description", "slack", "mail", "calendars", "default_sender"}:
            raise ValueError(f"Unknown field in [contexts.{name}].")
        if "default_sender" in context and not valid_address(context["default_sender"]):
            raise ValueError("Provide one plain email address for default_sender.")
        description = context.get("description")
        if not isinstance(description, str) or not description.strip() or len(description) > 8000:
            raise ValueError(
                f"[contexts.{name}] needs a nonempty description of at most 8000 characters."
            )
        for key, available in (("slack", SLACK_CHOICES), ("mail", mail), ("calendars", calendars)):
            choices = context.setdefault(key, [])
            if not isinstance(choices, list) or any(
                not isinstance(entry, str) or entry not in available for entry in choices
            ):
                raise ValueError(f"Use known {key} entries in [contexts.{name}].")
            if len(choices) != len(set(choices)):
                raise ValueError(f"List each {key} entry only once in [contexts.{name}].")
    return contexts, mail, calendars


def read_config(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Context settings must be a regular file.")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError("Context settings must be a regular file.")
        return file.read(MAX_CONFIG_BYTES + 1).decode("utf-8")


def save_config(path, text, previous=None):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(text.encode("utf-8"))
            file.flush()
            if previous is None:
                # Create without overwriting a file that appeared after startup.
                os.link(temporary, path)
            else:
                try:
                    prior = read_config(path)
                except FileNotFoundError as error:
                    raise ValueError("Configuration removed on disk. Restart to reload.") from error
                if prior != previous:
                    raise ValueError("Configuration changed on disk. Restart to load it.")
                os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def samples(channels=CHANNELS, dms=DMS):
    yield message(
        "projector-mail",
        "08:40",
        "Equipment <desk@example.test>",
        "Projector pickup",
        "PILOT-1",
        "Ready at the front desk.",
    )
    yield message(
        "booking",
        "09:18",
        "Facilities <rooms@example.test>",
        "Room booking",
        summary="Confirm seating for room 204 by noon.",
    )
    selected = {"#" + name.removeprefix("#") for name in channels}.union(dms)
    threads = {}
    for chat, mid, parent, time, author, text in POSTS:
        if chat in selected:
            threads.setdefault((chat, parent or mid), []).append(
                {"author": PEOPLE[author], "time": time, "text": text, "own": author == "alex"}
            )
    for (chat, mid), posts in threads.items():
        last = posts[-1]
        task = "PILOT-1" if mid == "projector-slack" else None
        row = message(mid, last["time"], last["author"], last["text"], task)
        if not chat.startswith("#"):
            reason = "Direct message"
        elif "@Alex" in last["text"]:
            reason = "Mention"
        elif posts[0]["own"] and len(posts) > 1:
            reason = "Thread reply"
        else:
            reason = "Channel thread" if len(posts) > 1 else "Channel post"
        row["slack"] = {
            "workspace": "Oak Studio",
            "conversation": chat if chat.startswith("#") else "DM",
            "reason": reason,
            "posts": posts,
        }
        if last["own"]:
            row.update(seen=True, reviewed=True, reviewed_contexts=["pilot"], triage_contexts=[])
        yield row


def policy(name):
    return {
        "name": name,
        "processor": "default",
        "triage": True,
        "views": ["Triage", "Mail", "Task", "Briefing", "Calendar"],
        "default_view": "Triage",
        "on_update": False,
        "daily": False,
    }


def preview_calendar(contexts, calendars):
    """Share one read-only sample occurrence across all subscribing contexts."""
    sources, events = [], []
    for name in calendars:
        owners = [cid for cid, fields in contexts.items() if name in fields["calendars"]]
        if not owners:
            continue
        hour = 11 + len(events) % 8
        sources.append({"name": name, "contexts": owners, "writable": False})
        events.append(
            {
                "id": name,
                "calendar": name,
                "kind": "busy",
                "title": f"{name} · Sample appointment",
                "start": f"{TODAY}T{hour:02}:00",
                "end": f"{TODAY}T{hour:02}:30",
            }
        )
    return {"calendars": sources, "events": events}


def mail_body(mid):
    if mid.startswith("mail-"):
        return f"This is a local example for the {mid.removeprefix('mail-')} mail account."
    return MAIL[mid]


# Mirror src/prototype/db/review/deadline.rs in the standalone offline preview.
MONTHS = {
    name: month
    for month, aliases in enumerate(
        (
            "jan january januar",
            "feb february februar",
            "mar march mär märz maerz mrz",
            "apr april",
            "may mai",
            "jun june juni",
            "jul july juli",
            "aug august",
            "sep sept september",
            "oct october okt oktober",
            "nov november",
            "dec december dez dezember",
        ),
        start=1,
    )
    for name in aliases.split()
}
DIRECTIVE = re.compile(r"""(?ix)
    \b(?P<clear>(?:no|without)\s+(?:a\s+)?deadline
        |(?:keine|ohne)\s+(?:deadline|frist)
        |deadline\s*[:=]?\s*(?:clear|none))\b
    |(?:\b(?:deadline|due(?:\s+date)?|by|until|bis(?:\s+zum)?|frist|fällig|spätestens)\b\s*[:=]?\s*|^)
     (?P<day>
        (?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4}|today|tomorrow|heute|morgen|übermorgen)\b
        |(?P<number>\d{1,2})(?:st|nd|rd|th|\.)?\s+(?:of\s+)?(?P<month>MONTHS)\b
         (?:\.?(?:,\s*|\s+)(?P<year>\d{4})\b)?\.?
     )
""".replace("MONTHS", "|".join(MONTHS)))


def named_deadline(match):
    month = MONTHS[match["month"].lower()]
    day = int(match["number"])
    if match["year"]:
        return date(int(match["year"]), month, day)
    year = TODAY.year
    if (month, day) < (TODAY.month, TODAY.day):
        year += 1
    if (month, day) == (2, 29):
        while not isleap(year):
            year += 1
    return date(year, month, day)


def action_deadline(header, note):
    # Last explicit instruction wins. Bare dates must stand alone.
    for match in reversed(list(DIRECTIVE.finditer(note))):
        if match["clear"]:
            return None
        if match.start("day") == 0 and match.end("day") != len(note):
            continue
        day = match["day"].lower()
        offsets = {"today": 0, "heute": 0, "tomorrow": 1, "morgen": 1, "übermorgen": 2}
        if day in offsets:
            return (TODAY + timedelta(days=offsets[day])).isoformat()
        try:
            if match["month"]:
                return named_deadline(match).isoformat()
            pattern = "%d.%m.%Y" if "." in day else "%Y-%m-%d"
            return datetime.strptime(day, pattern).date().isoformat()
        except ValueError:
            raise ValueError("Invalid deadline. Use YYYY-MM-DD or DD.MM.YYYY") from None
    return (parsedate_to_datetime(header).date() + timedelta(days=3)).isoformat()


def matches(row, query):
    if query.startswith("thread:"):
        return query == "thread:" + row["thread"]
    fields = [
        row["from"],
        row["subject"],
        row["summary"],
        row.get("note"),
        row["issue"],
        *row["contexts"],
    ]
    if "slack" in row:
        info = row["slack"]
        fields.extend(["Slack", info["workspace"], info["conversation"], info["reason"]])
        for post in info["posts"]:
            fields.extend([post["author"], post["text"]])
    else:
        fields.extend(["Email", row["to"], mail_body(row["id"])])
    return any(query.casefold() in field.casefold() for field in fields if field)


class Preview(socketserver.UnixStreamServer):
    def __init__(self, path, channels, dms, config=None):
        self.config_path = Path(config) if config is not None else None
        self.context_config, self.contexts, self.mail, self.calendars = defaults(channels, dms)
        if self.config_path:
            try:
                self.context_config = read_config(self.config_path)
            except FileNotFoundError:
                save_config(self.config_path, self.context_config)
            else:
                self.contexts, self.mail, self.calendars = parse_config(self.context_config)
        primary = "pilot" if "pilot" in self.contexts else next(iter(self.contexts))
        self.todos = {}
        self.new_task("Arrange the projector", primary)
        self.manual = set()
        # Keep the entire fixture in memory. An unselected source starts
        # without memberships and becomes visible on first subscription.
        rows = sorted(samples((*CHANNELS, "garden")), key=lambda row: row["timestamp"])
        self.rows = {row["id"]: row for row in rows}
        for row in rows:
            row.update(contexts=[], reviewed_contexts=[], triage_contexts=[])
        self.route(self.rows, self.contexts, self.mail)
        self.reviews = []
        self.generation = 1
        super().__init__(str(path), Handler)

    def route(self, rows, contexts, mail):
        for account in mail:
            mid = f"mail-{account}"
            if account != "office" and mid not in rows:
                row = message(
                    mid, "10:01", "Preview <preview@example.test>", f"Sample email for {account}"
                )
                row.update(contexts=[], triage_contexts=[])
                rows[mid] = row
        for mid, row in rows.items():
            if row["ignored"] or mid in self.manual:
                continue
            if row["contexts"] and (row["issue"] or row["reviewed"]):
                continue
            if "slack" in row:
                field, source = "slack", CONVERSATIONS[mid]
            else:
                field, source = "mail", "office" if mid in MAIL else mid.removeprefix("mail-")
                if source in mail:
                    row["to"] = f"Alex <{mail[source]['address']}>"
            targets = [name for name, cfg in contexts.items() if source in cfg[field]]
            if not row["contexts"] and not targets:
                continue
            if not row["contexts"] and row["reviewed"]:
                # The sample projector messages are linked only if they arrive in
                # the same context as the example task. Our own posts stay read.
                if row["issue"] and self.todos[row["issue"]]["context"] not in targets:
                    row.update(issue=None, seen=False, reviewed=False)
                else:
                    row["reviewed_contexts"] = targets.copy()
            reviewed = row["reviewed_contexts"]
            archived = [c for c in row["contexts"] if c not in contexts]
            row["contexts"] = list(dict.fromkeys([*targets, *reviewed, *archived]))
            # A subscription change never completes a review. The visible
            # snapshot computes read status using just the active contexts.
            row["triage_contexts"] = [c for c in row["contexts"] if c not in reviewed]

    def configure(self, req):
        if type(req.get("generation")) is not int or req["generation"] != self.generation:
            raise ValueError("Preview changed. Refresh before editing contexts.")
        text = req.get("config")
        contexts, mail, calendars = parse_config(text)
        rows = deepcopy(self.rows)
        self.route(rows, contexts, mail)
        staged = req.get("staged", [])
        if not isinstance(staged, list):
            raise TypeError("Expected a list of staged choices.")
        for pair in staged:
            if (
                not isinstance(pair, list)
                or len(pair) != 2
                or not all(isinstance(s, str) for s in pair)
            ):
                raise ValueError("Expected a context and message ID for each staged choice.")
            name, mid = pair
            if name not in contexts or mid not in rows or name not in rows[mid]["triage_contexts"]:
                raise ValueError(
                    "Apply or clear staged choices before removing their context or source."
                )
        if self.config_path:
            save_config(self.config_path, text, self.context_config)
        self.context_config, self.contexts, self.rows = text, contexts, rows
        self.mail, self.calendars = mail, calendars
        self.generation += 1
        return self.request({"op": "list"})

    def new_task(self, title, context, deadline=None):
        key = f"PILOT-{len(self.todos) + 1}"
        self.todos[key] = {
            "key": key,
            "title": title,
            "summary": "",
            "context": context,
            "deadline": deadline,
            "priority": 2,
            "revision": 1,
            "completed": False,
            "notes": [],
            "checklist": [],
            "sync": "local only",
        }
        return key

    def request(self, req):
        op = req["op"]
        if op == "changes":
            return self.generation
        if op == "bodies":
            return [mail_body(mid) for mid in req["ids"]]
        if op == "review":
            return self.review(req)
        if op == "edit":
            return self.edit(req)
        if op == "preview_contexts":
            return self.configure(req)
        if op not in ("list", "archive"):
            raise ValueError("This operation is unavailable in the offline preview.")
        query = req.get("query", "")
        context = req.get("context")
        if context is not None and context not in self.contexts:
            raise ValueError("Unknown archive context.")
        rows = []
        for row in self.rows.values():
            if row["ignored"] or not any(c in self.contexts for c in row["contexts"]):
                continue
            visible = row.copy()
            for membership in ("contexts", "triage_contexts", "reviewed_contexts"):
                visible[membership] = [c for c in row[membership] if c in self.contexts]
            visible["seen"] = visible["reviewed"] = all(
                c in visible["reviewed_contexts"] for c in visible["contexts"]
            )
            rows.append(visible)
        # Scope the Mail page alone. Triage and linked tasks still need rows
        # from other contexts even while a local search is active.
        ids = [
            r["id"]
            for r in rows
            if (context is None or context in r["contexts"]) and matches(r, query)
        ]
        page = {
            "generation": self.generation,
            "context_filter": True,
            "query": query,
            "ids": ids,
            "total": len(ids),
        }
        if context is not None:
            page["context"] = context
        tasks = [t for t in self.todos.values() if t["context"] in self.contexts]
        for task in tasks:
            key = task["key"]
            task["notes"] = [r["note"] for r in rows if r["issue"] == key and r.get("note")]
        return {
            "slack_preview": True,
            "context_config": self.context_config,
            "slack_choices": SLACK_CHOICES,
            "page": page,
            "messages": rows,
            "todos": tasks,
            "projects": [],
            "policies": [policy(name) for name in self.contexts],
            "planning": {
                **preview_calendar(self.contexts, self.calendars),
                "today": TODAY.isoformat(),
                "now": f"{TODAY}T10:05",
                "timezone": "Europe/Berlin",
                "briefing": [
                    {"key": task["key"], "group": "Priority", "reason": "P2 priority"}
                    for task in tasks
                    if not task["completed"]
                ],
            },
            "status": {"automatic": False, "pending": 0, "held": 0, "updates": 0},
        }

    def edit(self, req):
        action, _, arg = req["line"].strip().partition(" ")
        if action not in ("done", "reopen", "note"):
            raise ValueError("This preview supports task status and notes only.")
        task = self.todos[req["key"]]
        if req["revision"] != task["revision"] or task["context"] not in self.contexts:
            raise ValueError("Task changed. Refresh before editing.")
        if action == "note":
            task["note"] = arg.strip() or None
        else:
            task["completed"] = action == "done"
        task["revision"] += 1
        self.generation += 1
        return {"action": action, "issue": task["key"], "request_id": req["request_id"]}

    def review(self, req):
        row = self.rows[req["message_id"]]
        context = req.get("context") or next(iter(row["contexts"]), None)
        if (
            row["revision"] != req["revision"]
            or row["ignored"]
            or context not in self.contexts
            or context not in row["contexts"]
        ):
            raise ValueError("Message changed. Refresh before deciding.")
        action, _, arg = req["line"].strip().partition(" ")
        arg = arg.strip()
        if action in ("needs-reply", "needs-action"):
            if not row["issue"]:
                title = row["subject"]
                if "slack" in row:
                    title = title.removeprefix("@Alex ")
                    if action == "needs-reply":
                        title = f"Reply to {row['from']} in {row['slack']['conversation']}"
                deadline = action_deadline(row["date"], arg) if action == "needs-action" else None
                row["issue"] = self.new_task(title, context, deadline)
            if arg:
                row["note"] = arg
        elif action in ("assign-task", "reassign-task"):
            task = self.todos.get(arg.upper())
            if not task or task["context"] != context:
                raise ValueError("Choose a task in this context.")
            row["issue"] = task["key"]
        elif action == "unlink-task":
            row["issue"] = None
        elif action == "message-note":
            row["note"] = arg or None
        elif action in ("wrong-context", "add-context"):
            if arg not in self.contexts or arg == context:
                raise ValueError("Choose a different context.")
            if action == "wrong-context":
                row["contexts"].remove(context)
            # A subscription may have added this destination since staging.
            if arg not in row["contexts"]:
                row["contexts"].append(arg)
            self.manual.add(row["id"])
        elif action == "ignore" or (action == "ignore-sender" and "slack" not in row):
            row["ignored"] = True
        elif action != "acknowledge":
            raise ValueError("Unsupported action in this preview.")

        mark = action in ("needs-reply", "needs-action", "assign-task", "acknowledge")
        if mark and context not in row["reviewed_contexts"]:
            row["reviewed_contexts"].append(context)
        pending = [c for c in row["contexts"] if c not in row["reviewed_contexts"]]
        row["triage_contexts"] = [] if row["issue"] or row["ignored"] else pending
        row["seen"] = row["reviewed"] = not pending
        row["revision"] += 1
        self.generation += 1
        self.reviews.append(req)
        return {"action": action, "issue": row["issue"], "request_id": req["request_id"]}


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        envelope = json.loads(self.rfile.readline())
        response = {"version": envelope["version"]}
        try:
            response["result"] = self.server.request(envelope["request"])
        except (KeyError, OSError, TypeError, ValueError) as error:
            response["error"] = str(error)
        self.wfile.write(json.dumps(response).encode() + b"\n")


@contextmanager
def preview(root, channels=CHANNELS, dms=DMS, config=None):
    """Run a disposable service in a private, empty directory."""
    root = Path(root)
    if root.stat().st_mode & 0o077:
        raise ValueError("Use a private directory.")
    path = root / "state.sock"
    marker = root / ".prototype"
    marker.touch(exist_ok=False)
    try:
        with Preview(path, channels, dms, config) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                yield server
            finally:
                server.shutdown()
                worker.join()
                path.unlink()
    finally:
        marker.unlink()
