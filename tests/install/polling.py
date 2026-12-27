"""Verify manual filing and optional upstream diagnostics against mail_fixture only."""

import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import desktop
from desktop import check


def verify(c, case):
    st = c.cli("status")
    live = st["live"]
    upstream = live.get("fetchmail")
    if case.startswith("monitor-"):
        wanted = case.split("-")[1]
        for _ in range(10):
            if upstream:
                (account,) = upstream["accounts"]
                if wanted == "healthy" and upstream["ok"]:
                    break
                if (
                    wanted == "failed"
                    and not upstream["ok"]
                    and account.get("failure") == "authentication"
                ):
                    break
                if (
                    wanted == "stale"
                    and not upstream["ok"]
                    and not account.get("failure")
                    and account.get("last_success")
                ):
                    break
            time.sleep(5)
            upstream = c.cli("status")["live"].get("fetchmail")
        else:
            raise RuntimeError("Unexpected upstream state")
        print("Verified", wanted, "Fetchmail indication independent of primary sync")
        return
    if case == "absent":
        check(not upstream, "Unexpected Fetchmail alert")
        print("Verified absent upstream monitor")
        return
    if case not in ("local", "future", "verify"):
        raise ValueError("Invalid fixture phase")

    def rows():
        return {r["id"]: r for r in c.cli("list")["messages"]}

    m = rows()
    for i in [1, 2, 3]:
        x = m[f"item-{i}@inbox.test"]
        check(x["contexts"] == ["misc"], "Unexpected automatic assignment")
        check(
            m[f"imap:fixture:7301:{i}"]["contexts"] == ["trials"],
            "Unexpected IMAP subscription",
        )
    for i in [1, 3]:
        id = f"item-{i}@inbox.test"
        if (case, i) in [("local", 1), ("future", 3)]:
            check(
                m[id]["triage_contexts"] == ["misc"], "Unexpected preexisting decision"
            )
            c.cli("review", id, "--revision", str(m[id]["revision"]), "acknowledge")
        if i == 1 or case != "local":
            check(
                rows()[id]["seen"] and not rows()[id]["triage_contexts"],
                "Decision not retained",
            )
    print("Verified", case, "review, new-only intake and independent extra mailbox")


if __name__ == "__main__":
    a = desktop.arguments()
    c = desktop.Client(a)
    c.main(keep=True)
    try:
        verify(c, os.environ.get("CHECK_SYNC", "verify"))
    finally:
        c.logout()
