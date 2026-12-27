"""Check natural 30 minute idle reclamation on the isolated two-slot lab.

First leave one synthetic misc session detached with interaction.py --keep.
Run this with --negative while it is ineligible, then again with no flags
after half an hour. This test never changes the clock or alters timestamps.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import desktop
from interaction import Transport, exercise, wait, check


class Context(Transport):
    def __init__(self, base, context):
        super().__init__(base.home)
        self.context = context

    def operation(self, op, **args):
        return super().operation(op, ctx=self.context, **args)

    def stop(self):
        state = self.operation("inspect")
        if state["state"] in ("running", "starting"):
            self.operation("stop", lease=state["lease"])


def test(base, before):
    state = base.operation("inspect")
    check(
        state["capacity"] == 2 and len(state["slots"]) == 1,
        "Need exactly one session in the two-slot lab",
    )
    check(
        state["state"] == "running"
        and state["model"] == "idle"
        and not state["connected"]
        and state["idle_since"],
        "Detach the test session and wait for an idle signal",
    )
    check(state["eligible"] != before, "Wait until the selected eligibility threshold")
    a, b = Context(base, "orders"), Context(base, "invoices")
    try:
        with a.attach("codex"):
            check(
                len(a.operation("inspect")["slots"]) == 2,
                "Expected both slots occupied",
            )
            if before:
                result = b.operation("open", provider="codex")
                check(result["state"] == "capacity", "Ineligible session selected")
                current = base.operation("inspect")
                check(
                    current["lease"] == state["lease"]
                    and current["state"] == "running",
                    "Original lease lost",
                )
                print(
                    "Verified an ineligible detached session survives capacity pressure"
                )
                return
            with b.attach("codex"):
                check(a.operation("inspect")["connected"], "Attached session lost")
                current = base.operation("inspect")
                check(
                    current["lease"] == state["lease"]
                    and current["state"] == "closed"
                    and current["reason"] == "idle_capacity",
                    "Wrong idle decision",
                )
                print("Verified natural idle eligibility, demand and lease reclamation")
    finally:
        b.stop()
        a.stop()
        wait(
            lambda: all(
                c.operation("inspect")["state"] in ("idle", "closed") for c in (a, b)
            ),
            "Closing test sessions stalled",
            90,
        )


if __name__ == "__main__":
    args = desktop.arguments()
    exercise(args, lambda base: test(base, args.negative))
