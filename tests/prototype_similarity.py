#!/usr/bin/env python3
"""Rehearse the similarity trial against the real pilot sockets and a disposable DB."""

import argparse
import tempfile
from pathlib import Path
from uuid import UUID, uuid4

from prototype_live import POLICIES, Adapter, database, deploy, read, run, serve, sql

MODEL = "mistral-embed"
SENDER = "Offers <offers+weekly@Sender.Test>"
EXAMPLE = [1.0, 0.0] + [0.0] * 1022
NEAR = [0.999, 0.01] + [0.0] * 1022
OTHER = [0.0, 1.0] + [0.0] * 1022


def mid(uid):
    return f"message-{uid}@demo.test"


def source(uid, *, sender=SENDER, context="prints", parent=None, seen=False, old=False):
    return {
        "key": f"demo-{uid}",
        "uid": uid,
        "mail": {
            "id": mid(uid),
            "fingerprint": f"{uid:064x}",
            "timestamp": (1 if old else 1_800_000_000) + uid,
            "from": sender,
            "to": "reader@demo.test",
            "cc": "",
            "date": "Friday",
            "subject": f"Offer {uid}",
            "summary": "",
            "seen": seen,
        },
        "parents": [mid(parent)] if parent else [],
        "contexts": [context] if context else [],
    }


def rehearse(root, binary, base):
    adapter = root / "adapter"
    adapter.mkdir(mode=0o700)
    cli = [binary, "prototype", "--dir", root / "home"]
    options = ["--live-policy", POLICIES, "--adapter-dir", adapter]
    call = Adapter(adapter)

    def get(uid):
        return next(m for m in read(cli, "list")["messages"] if m["id"] == mid(uid))

    def review(uid, line, *, denied=False):
        row = get(uid)
        args = [
            "review",
            row["id"],
            "--revision",
            str(row["revision"]),
            "--request-id",
            str(uuid4()),
            line,
        ]
        if denied:
            run(cli, *args, ok=False)
            return
        receipt = read(cli, *args)
        assert read(cli, *args) == receipt

    def claim():
        return call("similarity_next", model=MODEL, preparation="mail-v1")

    def finish(job, vector, problem=None):
        assert job and UUID(job["id"])
        uid = int(job["key"].removeprefix("demo-"))
        assert job["fingerprint"] == f"{uid:064x}"
        # A lost acknowledgement causes usage_meter.deliver to retry the
        # same receipt. A retry must never reapply flags or count tokens twice.
        for _ in range(2):
            assert (
                call(
                    "similarity_finish",
                    id=job["id"],
                    vector=vector,
                    total_tokens=11 if vector else None,
                    problem=problem,
                )
                is True
            )

    def visible(uid, context="prints"):
        row = get(uid)
        assert not row["seen"] and not row["ignored"] and not row["reviewed_contexts"]
        assert row["triage_contexts"] == [context] and not row["issue"]
        return row

    with database(root, disposable=True) as (db, container):
        db = deploy(cli, db, container, base)
        with serve(cli, db, *options):
            call("inventory", max_uid=10, validity=500, classify_from="2020-01-01")
            # Exercise the stored policy check even on installations whose
            # workspace launcher uses the legacy context catalog.
            strict = (
                "UPDATE pilot.contexts SET gdpr_strict=true WHERE name='studio-class'"
            )
            sql(container, strict)
            call(
                "capture",
                rows=[
                    source(1),
                    source(
                        2,
                        sender="Another name <offers+weekly@sender.test>",
                        context="sports",
                    ),
                    source(3),
                    source(4, sender="Offers <offers@sender.test>"),
                    source(5, seen=True),
                    source(6, old=True),
                    source(7, context="studio-class"),
                    source(8, sender="Ambiguous <one@test.test>, <two@test.test>"),
                    source(9),
                    source(10),
                    source(11, context=None),
                ],
            )
            call("imported")
            review(9, "needs-action")
            review(10, "ignore")
            (flag,) = call("flags")
            assert flag["id"] == mid(9)
            call("flag_result", id=flag["id"], revision=flag["revision"], verified=True)
            assert not read(cli, "status")["live"]["similarity"]["enabled"]
            review(1, "ignore-similar", denied=True)
            assert claim() is None
            status = read(cli, "status")["live"]["similarity"]
            assert status["enabled"] and status["trial"]
            for uid in (7, 8, 9):
                review(uid, "ignore-similar", denied=True)
            review(1, "ignore-similar")
            pending = visible(1)
            assert pending["similarity_pending"] and not pending.get("similar_ignored")
            seed = claim()
            assert seed["key"] == "demo-1"
            assert read(cli, "usage")["totals"]["incomplete"] == 1
            finish(seed, EXAMPLE)
            seed_row = visible(1)
            assert seed_row["similar_example"] and seed_row["similar_ignored"]
            assert not seed_row.get("similarity_pending")
            # Only eligible, routed messages from this exact address are leased.
            remaining = {"demo-2": NEAR, "demo-3": OTHER}
            while remaining:
                job = claim()
                finish(job, remaining.pop(job["key"]))
            generation = read(cli, "list")["page"]["generation"]
            assert claim() is None
            assert read(cli, "list")["page"]["generation"] == generation
            match = visible(2, "sports")
            assert match["similar_ignored"] and not match.get("similar_example")
            assert not visible(3).get("similar_ignored")
            assert not visible(4).get("similar_ignored")
            for uid in (5, 6, 7, 9):
                assert not get(uid).get("similar_ignored")
            status = read(cli, "status")["live"]["similarity"]
            assert status["examples"] == status["matched"] == 1
            assert not call("flags") and not read(cli, "ignored-senders")
            assert len(read(cli, "list")["todos"]) == 1
            report = read(cli, "usage")
            assert [r["activity"] for r in report["activities"]] == ["mail_embed"]
            assert all(
                r["provider"] == "mistral" and r["model"] == MODEL
                for r in report["groups"]
            )
            totals = report["totals"]
            assert totals["calls"] == totals["measured"] == 3
            assert totals["total_tokens"] == totals["input_tokens"] == 33
            assert totals["output_tokens"] == 0

        with serve(cli, db, *options):
            sql(container, strict)
            assert not read(cli, "status")["live"]["similarity"]["enabled"]
            assert visible(2, "sports")["similar_ignored"]
            assert claim() is None  # The negative result also survived the restart.
            call("capture", rows=[source(12, parent=1), source(13, parent=9)])
            job = claim()
            assert job["key"] == "demo-12" and get(13)["issue"]
            finish(job, NEAR)
            assert visible(12)["similar_ignored"] and claim() is None
            # Withdrawing the rule while a provider call is in flight must
            # preserve the usage receipt without reintroducing a flag.
            call("capture", rows=[source(14, parent=1)])
            job = claim()
            assert job["key"] == "demo-14"
            review(2, "unignore-similar")
            finish(job, NEAR)
            assert claim() is None
            status = read(cli, "status")["live"]["similarity"]
            assert status["examples"] == status["matched"] == 0
            for uid in (1, 2, 12, 14):
                row = get(uid)
                assert not row.get("similar_ignored") and not row.get("similar_example")
            assert read(cli, "usage")["totals"]["total_tokens"] == 55
            review(1, "ignore-similar")
            job = claim()
            assert job["key"] == "demo-1"  # Withdrawal dropped the cached vector.
            finish(job, None, "provider")
            assert not visible(1).get("similar_ignored") and not call("flags")
            totals = read(cli, "usage")["totals"]
            assert totals["failed"] == 1 and not totals["incomplete"]
            assert totals["total_tokens"] == 55
            # A failed example authorizes no comparisons. Explicitly withdraw,
            # then try again, promoting a candidate during its existing lease.
            assert claim() is None
            review(1, "unignore-similar")
            review(1, "ignore-similar")
            finish(claim(), EXAMPLE)
            job = claim()
            promoted = int(job["key"].removeprefix("demo-"))
            review(promoted, "ignore-similar")
            for _ in range(3):
                candidate = claim()
                assert candidate["key"] != job["key"]
                finish(candidate, OTHER)
            assert claim() is None
            finish(job, OTHER)
            assert visible(promoted)["similar_example"]
            assert read(cli, "status")["live"]["similarity"]["matched"] == 3
            # Acknowledging an example retires it from Triage only. Ignoring
            # one removes its evidence and re-scores the other cached rows.
            review(1, "acknowledge")
            assert get(1)["similar_example"] and not get(1)["triage_contexts"]
            (ack,) = call("flags")
            assert ack["id"] == mid(1) and ack["seen"]
            call("flag_result", id=ack["id"], revision=ack["revision"], verified=True)
            review(promoted, "ignore")
            assert read(cli, "status")["live"]["similarity"]["matched"] == 0
            assert claim() is None
            review(1, "unignore-similar")
            assert not get(1).get("similar_example")
            embedding_roundtrip(root, adapter, cli, call, review, visible)
        print(
            "Passed trial visibility, sender and policy gates, usage, restart and undo"
        )


def embedding_roundtrip(root, adapter, cli, call, review, visible):
    """Scan real Maildir files, lease them and record only the fake provider's usage."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from prototype_live import Mailbox, ensure_source
    from similarity import step

    mailroot = root / "synthetic-mail"
    mailbox = Mailbox(mailroot, adapter)
    for folder in ("cur", "new", "tmp"):
        (mailbox.inbox / folder).mkdir(parents=True)
    (mailbox.inbox / ".uidvalidity").write_text("91\n1000\n")
    (mailroot / "mail-sync.lock").touch()
    (mailroot / "classify-from").write_text("2020-01-01")
    requests = []

    class FakeEmbedder(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, data))
            vector = EXAMPLE if len(requests) == 1 else NEAR
            body = json.dumps(
                {"model": MODEL, "total_tokens": 7, "embeddings": [vector]}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    before = read(cli, "usage")["totals"]
    with HTTPServer(("127.0.0.1", 0), FakeEmbedder) as http:
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            for uid, parent in ((91, 4), (92, 91)):
                ensure_source(
                    mailroot,
                    uid,
                    mid(uid),
                    f"Deal {uid}",
                    "Save 20% https://example.test/secret\n> Quoted history",
                    sender="Sale <sale@shop.test>",
                    parent=mid(parent),
                )
                assert mailbox.scan(call, []) == 1
                if uid == 91:
                    review(uid, "ignore-similar")
                assert step(call, mailbox, http.server_address) == 1
                row = visible(uid)
                assert row["similar_ignored"]
                assert bool(row.get("similar_example")) == (uid == 91)
                assert step(call, mailbox, http.server_address) is False
        finally:
            http.shutdown()
            thread.join()
    assert requests == [
        (
            "/embed",
            {
                "model": MODEL,
                "input_type": "document",
                "texts": [f"Deal {uid}\nSave 20%"],
            },
        )
        for uid in (91, 92)
    ]
    after = read(cli, "usage")["totals"]
    assert after["measured"] == before["measured"] + 2
    assert after["input_tokens"] == before["input_tokens"] + 14
    assert not call("flags")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--deployment-base", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mra-similarity-") as tmp:
        rehearse(Path(tmp), args.binary.resolve(), args.deployment_base)
