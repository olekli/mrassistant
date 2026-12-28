#!/usr/bin/env python3
"""Pilot adapters for the already synchronized mailbox, inference, registers and iCloud."""

import argparse
import csv
import hashlib
import http.client
import json
import os
import re
import signal
import socket
import stat
import sys
import threading
from pathlib import Path

# Only bundled, read-only application modules. No imports from a context.
HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1] / "src")]

from accounts import Accounts
from analysis import Analysis
from broker import Broker
from flags import Flags
from icloud import snapshot
from mailbox_source import IncompleteScan, Mailbox, Server
from similarity import adapter_address
from similarity import step as similarity_step
from slack_source import SlackSource

MAX_FRAME = 16 * 1024 * 1024


def fetchmail_report(endpoint):
    """Direct cluster request with no ambient credentials, redirects or proxies."""
    host, port = endpoint.rsplit(":", 1)
    conn = http.client.HTTPConnection(host, int(port), timeout=2)
    try:
        conn.request("GET", "/v1/polls")
        response = conn.getresponse()
        if response.status != 200 or response.getheader("Content-Type") != "application/json":
            raise ValueError("Monitor unavailable")
        data = response.read(16385)
        if len(data) > 16384:
            raise ValueError("Invalid monitor response")
        report = json.loads(data)
        if not isinstance(report, dict):
            raise ValueError("Invalid monitor result")
        return report
    finally:
        conn.close()


def mail_sync(root):
    """Only numeric timing and a success bit may cross the adapter boundary."""
    path = root / "index" / "mrassistant-mail-sync.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 512:
                return None
            data = json.loads(stream.read(513))
        if (
            isinstance(data, dict)
            and set(data) == {"checked_at", "last_success", "ok", "interval_seconds"}
            and type(data["ok"]) is bool
            and all(type(data[k]) is int and 0 < data[k] < 2**63 for k in ("checked_at", "interval_seconds"))
            and (
                (data["last_success"] is None and not data["ok"])
                or (type(data["last_success"]) is int and 0 < data["last_success"] <= data["checked_at"])
            )
        ):
            return data
    except (OSError, ValueError):
        pass
    return None


REGISTERS = (
    ("order", "orders.tsv", "key item status expected_date street source"),
    (
        "return",
        "order-returns.tsv",
        "key item status received_on return_by period_days source",
    ),
    ("document", "order-documents.tsv", "order_key document_type source attachment"),
)


def registers(context):
    """Keep the original row and stable key, including item and parcel suffixes."""
    rows = []
    for kind, filename, columns in REGISTERS:
        file = context / filename
        if not file.exists():
            continue
        if file.is_symlink() or file.stat().st_size > 8 * 1024 * 1024:
            raise ValueError("Unexpected register")
        with file.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, delimiter="\t", quoting=csv.QUOTE_NONE)
            if reader.fieldnames != columns.split():
                raise ValueError("Unexpected columns")
            for row in reader:
                if (
                    None in row
                    or not row["source"]
                    or any(s is None for s in row.values())
                ):
                    raise ValueError("Incomplete register")
                key = row.get("key") or row["order_key"]
                number = key.split(":")[1].upper()
                if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./-]{0,63}", number):
                    raise ValueError("Invalid order identity")
                if kind == "document":
                    key += (
                        "/"
                        + hashlib.sha256(
                            json.dumps(row, sort_keys=True).encode()
                        ).hexdigest()
                    )
                rows.append({"kind": kind, "key": key, "number": number, "data": row})
    return rows


class Adapter:
    def __init__(self, path):
        self.socket = str(path / "worker.sock")

    def __call__(self, op, **args):
        data = json.dumps(dict(op=op, **args), ensure_ascii=False).encode() + b"\n"
        if len(data) > MAX_FRAME:
            raise ValueError("Adapter request too large")
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(45)
            sock.connect(self.socket)
            sock.sendall(data)
            with sock.makefile("rb") as stream:
                answer = json.loads(stream.readline(MAX_FRAME))
        if "error" in answer:
            raise ValueError("Adapter request rejected")
        return answer["result"]


class Worker:
    def __init__(self, args):
        self.args = args
        self.stop = threading.Event()
        self.call = Adapter(args.adapter)
        primary = os.getenv("MRASSISTANT_PRIMARY_CONFIG")
        account = None
        if primary:
            account = json.loads(Path(primary).with_name("config.json").read_bytes())["account"]
        self.mailbox = Mailbox(args.root, args.adapter, account=account)
        self.server = Server(args.adapter, self.mailbox)
        self.flags = Flags(self.mailbox, args.write_seen)
        self.policies = []
        self.ready = threading.Event()

    def loop(self, name, job, seconds, *, wait=False):
        failures = 0
        if wait:
            self.ready.wait()
        while not self.stop.is_set():
            try:
                delay = job()
                if delay is not False or (name in ("draft", "similarity", "task") and failures):
                    self.call("check", component=name, ok=True)
                if failures:
                    print(f"{name} resumed", flush=True)
                failures = 0
            except Exception as error:  # noqa: BLE001 - retry each independent feed, redact details
                failures += 1
                print(f"{name} delayed ({type(error).__name__})", flush=True)
                try:
                    self.call("check", component=name, ok=False)
                except (ValueError, OSError):
                    pass
                delay = min(900, (30 if name == "model" else 5) * 2 ** min(failures, 6))
            self.stop.wait(delay or seconds)

    def scan(self):
        try:
            captured = self.mailbox.scan(self.call, self.policies)
        except IncompleteScan:
            # One damaged file should not prevent new messages, flag
            # verification or context updates from making progress.
            self.ready.set()
            raise
        if captured:
            print(f"Captured {captured} messages", flush=True)
        self.ready.set()

    def baseline(self):
        orders = next(
            (p["name"] for p in self.policies if p.get("processor") == "orders"), None
        )
        if orders and not self.call("feeds")["registered"]:
            rows = registers(self.args.root / "contexts" / orders)
            if rows:
                result = self.call("register", rows=rows)
                print(f"Imported {result['inserted']} register rows", flush=True)

    def calendar(self):
        # A snapshot is requested at initial setup and explicitly by :refresh.
        # Idle polls must not report a calendar read or hide a prior outage.
        if self.call("feeds")["calendar"]:
            count = snapshot(
                self.args.root,
                self.args.binary,
                self.policies,
                self.call,
                self.args.timezone,
            )
            print(f"Read {count} appointments", flush=True)
            return None
        return False

    def run(self):
        while not self.stop.is_set():
            try:
                self.policies = self.call("config")
                break
            except (OSError, ValueError):
                self.stop.wait(2)
        if self.stop.is_set():
            return
        settings = self.call("source_settings")
        if not settings.get("contexts"):
            descriptions = {}
            for policy in self.policies:
                name = policy["name"]
                path = self.args.root / "contexts" / name / "description"
                if not path.exists() and ("Session" not in policy["views"] or policy.get("description")):
                    # The state service can seed these without Work directories.
                    continue
                descriptions[name] = path.read_text().strip()[:8000]
            settings = self.call("seed_settings", descriptions=descriptions)
        broker = None
        if self.args.inference == "broker":
            broker = Broker(
                self.call,
                self.args.broker_url,
                self.args.broker_token,
                self.args.broker_ca,
                batch_size=self.args.broker_batch_size or 4,
                pause=self.args.inference_pause_file,
            )
        analysis = Analysis(
            self.mailbox,
            self.call,
            {
                name: entry["description"]
                for name, entry in settings["contexts"].items()
            },
            broker=broker,
            policies={p["name"]: p.get("gdpr-strict") for p in self.policies},
            ledgers={p["ledger"]: p["name"] for p in self.policies if p.get("ledger")},
            # Only the starter catch-all is exclusively a fallback. Existing
            # installations can also assign their fallback as a topical context.
            fallback="misc"
            if any(p["name"] == "misc" and p.get("fallback") for p in self.policies)
            else None,
        )
        sources = self.args.accounts_dir
        accounts = Accounts(sources, self.call, self.args.timezone)
        slack = SlackSource(
            sources / "slack-token",
            Path(os.environ.get("MRASSISTANT_SOURCE_STATE", self.args.adapter))
            / "slack-state.json",
        )

        def fetch_slack():
            config = self.call("source_settings")
            ids = {
                key
                for context in config["contexts"].values()
                for key in context["slack"]
            }

            def directory(workspace_id, workspace, conversations):
                self.call(
                    "slack_catalog",
                    workspace_id=workspace_id,
                    workspace=workspace,
                    conversations=conversations,
                )

            return slack.poll(
                ids,
                directory,
                lambda row: self.call("slack_thread", **row),
                workspace_id=config.get("workspace_id"),
            )

        turns = 0

        def model():
            nonlocal turns
            settings = self.call("source_settings")
            analysis.descriptions = {
                name: entry["description"]
                for name, entry in settings["contexts"].items()
            }
            # User-added contexts follow the server's default policy. A
            # provisioned policy, including strict routing, always wins.
            analysis.policies = {
                **dict.fromkeys(analysis.descriptions, False),
                **{p["name"]: p.get("gdpr-strict") for p in self.policies},
            }
            if analysis.step(threads_first=turns % 4 == 3, skip_tasks=True):
                turns += 1
                return self.args.model_interval
            if analysis.backfill():
                return self.args.model_interval
            return 8

        def instructions():
            # Keep task notes responsive during long mail scans or imports.
            # An idle poll must not touch the state generation every two seconds.
            return 1 if analysis.step(tasks_only=True) else False

        def start(name, job, interval, wait=False):
            threading.Thread(
                target=self.loop,
                args=(name, job, interval),
                kwargs={"wait": wait},
                daemon=True,
            ).start()

        self.server.start()
        if getattr(self.args, "primary_disabled", False):
            self.ready.set()
        else:
            start("mail", self.scan, 45)
        start("accounts", lambda: accounts.poll(self.call("source_settings")), 90)
        start("slack", fetch_slack, 30)
        if self.args.register:
            start("register", self.baseline, 3600, True)
        if self.args.calendar:
            start("calendar", self.calendar, 15)
        if self.args.flags:
            start("flags", lambda: self.flags.sync(self.call), 12, True)
        if self.args.embeddings_url:
            start(
                "similarity",
                lambda: similarity_step(
                    self.call,
                    self.mailbox,
                    self.args.embeddings_url,
                    self.args.inference_pause_file,
                ),
                10,
                True,
            )
        else:
            # Clear any stale error from a previously enabled worker.
            try:
                self.call("check", component="similarity", ok=True)
            except (ValueError, OSError):
                pass
        if broker:
            start("inference", broker.refresh, 20)
        else:
            blocked = (
                {"mail_classify": "denied"} if self.args.inference == "codex" else {}
            )
            self.call("inference_status", mode=self.args.inference, blocked=blocked)
        if self.args.inference != "off":
            # An explicit draft request shouldn't wait behind a history import
            # or a long context refresh. Each generation is leased separately.
            start("draft", analysis.draft, 3)
            start("task", instructions, 2)
            start("model", model, self.args.model_interval, True)
        if self.args.fetchmail_monitor:
            threading.Thread(target=self.monitor, daemon=True).start()
        while not self.stop.is_set():
            if self.server.socket.fileno() < 0:
                raise RuntimeError("Source reader stopped")
            try:
                self.call("check", component="worker", ok=True)
                # The mail scan can block on the sync lock. Sample the pull
                # independently and repeat it after a state-service restart.
                if (report := mail_sync(self.args.root)) is not None:
                    self.call("mail_sync", report=report)
            except (ValueError, OSError):
                pass
            self.stop.wait(10)
        self.server.shutdown()
        self.server.server_close()

    def monitor(self):
        # A failed or slow health request cannot delay ingestion, indexing,
        # worker heartbeats, or the independent primary IMAP clock.
        while not self.stop.is_set():
            try:
                report = fetchmail_report(self.args.fetchmail_monitor)
                self.call("fetchmail", report=report)
            except (OSError, ValueError, RecursionError, http.client.HTTPException):
                try:
                    self.call("fetchmail", report=None)
                except (OSError, ValueError):
                    pass
            self.stop.wait(10)


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--accounts-dir", type=Path, default=Path("/accounts"))
    parser.add_argument("--adapter", type=Path, required=True)
    parser.add_argument("--binary", default="mrassistant")
    parser.add_argument("--primary-disabled", action="store_true", help="Serve settings and secondary accounts without scanning primary mail")
    parser.add_argument("--register", action="store_true")
    parser.add_argument("--flags", action="store_true")
    parser.add_argument("--write-seen", action="store_true")
    parser.add_argument("--calendar", action="store_true")
    parser.add_argument("--fetchmail-monitor", metavar="HOST:PORT",
                        help="Read upstream poll results from the private log monitor")
    parser.add_argument(
        "--embeddings-url",
        type=adapter_address,
        help="Enable trial similarity flags via the Mistral embeddings adapter",
    )
    backend = parser.add_mutually_exclusive_group()
    backend.add_argument(
        "--model", action="store_true", help="Legacy alias for --inference codex"
    )
    backend.add_argument("--inference", choices=["off", "codex", "broker"])
    parser.add_argument("--broker-url")
    parser.add_argument("--broker-ca", type=Path)
    parser.add_argument(
        "--broker-token",
        type=Path,
        help="File containing only the pilot service credential",
    )
    parser.add_argument("--broker-batch-size", type=int, choices=range(1, 9))
    parser.add_argument("--inference-pause-file", type=Path)
    parser.add_argument("--model-interval", type=int, default=45)
    parser.add_argument("--timezone", default="Europe/Berlin")
    args = parser.parse_args(argv)
    if args.fetchmail_monitor is not None:
        match = re.fullmatch(r"[a-zA-Z0-9.-]+:([0-9]{1,5})", args.fetchmail_monitor)
        if not match or not 1 <= int(match.group(1)) <= 65535:
            parser.error("Use a Fetchmail monitor host and port")
    args.inference = args.inference or ("codex" if args.model else "off")
    required = (args.broker_url, args.broker_token, args.broker_ca)
    if args.inference == "broker":
        if not all(required):
            parser.error(
                "Broker mode requires --broker-url, --broker-token and --broker-ca"
            )
    elif any(required) or args.broker_batch_size or args.inference_pause_file:
        parser.error("Broker options require --inference broker")
    if args.write_seen and not args.flags:
        parser.error("--write-seen requires --flags")
    if args.model_interval < 1:
        parser.error("Use a positive model interval")
    return args


def main():
    args = arguments()
    os.umask(0o077)
    if args.inference != "codex":
        os.environ.pop("CODEX_HOME", None)
    for name in (
        "MRASSISTANT_PROTOTYPE_DATABASE_URL",
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "MISTRAL_API_KEY",
    ):
        os.environ.pop(name, None)
    worker = Worker(args)
    signal.signal(signal.SIGTERM, lambda *_: worker.stop.set())
    signal.signal(signal.SIGINT, lambda *_: worker.stop.set())
    worker.run()


if __name__ == "__main__":
    main()
