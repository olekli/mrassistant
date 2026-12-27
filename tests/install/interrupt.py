"""Inject one lost operator acknowledgement in an explicitly disposable rehearsal."""

from pathlib import Path
import os
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy/render"))
import cli
import recover
from store import need


class Interrupted(Exception):
    pass


def main():
    args = cli.arguments(sys.argv[1:])
    need(
        args.command in ("upgrade", "restore", "apply") and args.plan,
        "Pass a reviewed installation, upgrade or restore command",
    )
    site = cli.Site(args.dir, args.release)
    need(
        site.s["desktop"]["origin"] == "https://assistant.test"
        and site.s["desktop"]["issuer"] == "https://login.test"
        and os.environ.get("MRA_DISPOSABLE_CLUSTER") == site.ids["cluster"],
        "Require the disposable .test pair and explicit MRA_DISPOSABLE_CLUSTER UID",
    )
    write = cli.Kube.write
    fence = recover.fence_effects
    requested = os.environ.get("MRA_INTERRUPT_AFTER")
    if requested:
        from store import obj

        need(
            args.command == "apply"
            and requested in obj(site.base / "plan.json")["changes"],
            "Choose a resource identity from the reviewed fresh install plan",
        )

    def write_then_stop(kube, verb, resource, dry=False):
        from render import key

        result = write(kube, verb, resource, dry)
        selected = (
            key(resource) == requested
            if requested
            else resource["kind"] == "Deployment"
        )
        if not dry and selected and args.command != "restore":
            raise Interrupted(
                "after resource write and before receipt · " + key(resource)
            )
        return result

    def interrupt_restore(*a, **kw):
        fence(*a, **kw)
        raise Interrupted("after fencing the restored database")

    with (
        patch.object(cli.Kube, "write", write_then_stop),
        patch.object(recover, "fence_effects", interrupt_restore),
    ):
        try:
            cli.run(args)
        except Interrupted as error:
            print("Interrupted", error)
            return
    raise AssertionError("Expected the rehearsal to reach the fail point")


if __name__ == "__main__":
    os.umask(0o077)
    main()
