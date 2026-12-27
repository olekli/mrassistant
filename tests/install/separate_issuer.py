"""Private lab fixture for the compatible external issuer path.

Run against an unused, initialized test operator directory in a disposable
cluster. The identity service runs independently of the app, with its own
namespace, ephemeral database and real password and consent checks.
"""

from pathlib import Path
import argparse
import os
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy/render"))
import cli
from frontend import render_front
from workloads import namespace, empty
from store import need, obj, atomic

LAB = "mra-test-issuer"


def main(args):
    with cli.locked(args.dir):
        s = cli.Site(args.dir)
        k = cli.Kube(s.s)
        k.assert_bound(s)
        domain = s.s["desktop"]
        need(
            os.environ.get("MRA_DISPOSABLE_CLUSTER") == s.ids["cluster"]
            and domain["origin"] == "https://assistant.test"
            and domain["issuer"] == "https://login.test"
            and domain["identity"] == "bundled"
            and not s.state["objects"]
            and s.s["mail"]["primary"] == "disabled"
            and s.s["models"]["background"] == "off"
            and not s.s["sessions"]["providers"],
            "Require a new, empty .test lab",
        )
        s.release = cli.Release(s.base, s.s, s.directory)
        record = s.base / "test-issuer.json"
        if args.remove:
            from removal import assert_empty

            saved = obj(record)
            for item in reversed(saved):
                m = item["metadata"]
                now = k.get(item["kind"], m["name"], m.get("namespace"))
                if not now:
                    continue
                need(m["uid"] == now["metadata"]["uid"], "Resource replaced")
                if item["kind"] == "Namespace":
                    assert_empty(k, LAB)
                k.remove(now)
            return
        need(
            not record.exists() and not k.get("namespace", LAB), "Occupied test fixture"
        )
        items = []
        for item in [*namespace(LAB), *render_front(s)]:
            if "namespace" in item["metadata"]:
                item["metadata"]["namespace"] = LAB
            if item["kind"] == "Deployment":
                spec = item["spec"]["template"]["spec"]
                for i, v in enumerate(spec["volumes"]):
                    if v["name"] == "db":
                        spec["volumes"][i] = dict(name="db", **empty("256Mi"))
                for c in spec["containers"] + spec["initContainers"]:
                    c["imagePullPolicy"] = "Never"
            if item["kind"] == "NetworkPolicy":
                item["spec"]["egress"] = []
            written = k.write("create", item)
            items.append(
                {
                    "kind": item["kind"],
                    "metadata": {
                        key: value
                        for key, value in written["metadata"].items()
                        if key in ("uid", "name", "namespace")
                    },
                }
            )
            atomic(record, items)
            if item["kind"] == "Deployment":
                k.rollout(item)
        print(
            "Independent lab issuer ready. Use the same verified owner UUID and issuer CA."
        )


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", type=Path, required=True)
    parser.add_argument("--remove", action="store_true")
    main(parser.parse_args())
