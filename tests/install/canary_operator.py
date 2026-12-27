"""Private offline lab only. Never invoke on an installation containing user data.

A test harness substitutes synthetic provider references in the in-memory
deployment for dedicated, single-use test machines. Release images, trust
keys, role metadata, and the installer contain no synthetic sign-in path.
"""

from pathlib import Path
import os
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy/render"))
import cli
from bundle import Release, build
from store import need, read, atomic, obj


def fixtures(site):
    need(
        site.s["desktop"]["origin"] == "https://assistant.test"
        and site.s["desktop"]["issuer"] == "https://login.test",
        "Reserved synthetic domains required",
    )
    root = site.base.parent / "synthetic"
    need(
        root.name == "synthetic"
        and read(root / "cluster").decode().strip() == site.ids["cluster"],
        "Unidentified disposable cluster",
    )
    if site.s["mail"]["primary"] != "disabled":
        need(
            obj(site.base / "primary.json")["address"] == "owner@inbox.test",
            "Refusing a non-test mailbox",
        )
    need(
        site.s["mail"]["smtp"] == "disabled"
        and site.s["models"]["background"] == "off",
        "Disable all mail and model effects",
    )
    result = subprocess.check_output(
        ["nft", "list", "chain", "inet", "mra_offline", "forward"], text=True
    )
    need(
        'iifname "cni0"' in result and "drop" in result, "Test network is not isolated"
    )
    for p in site.s["sessions"]["providers"]:
        name = "fixture-" + p
        path = root / (name + ".oci.tar")
        reference = build.inspect(path, name, site.release.arch)["ref"]

        def loaded():
            cmd = subprocess.run(
                ["k3s", "crictl", "inspecti", reference], capture_output=True
            )
            return not cmd.returncode and reference.encode() in cmd.stdout

        if not loaded():
            subprocess.run(
                ["k3s", "ctr", "images", "import", "--local", "--digests", str(path)],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            subprocess.run(
                [
                    "k3s",
                    "ctr",
                    "images",
                    "tag",
                    build.TAG + name + ":" + build.VERSION,
                    reference,
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            for _ in range(25):
                if loaded():
                    break
                time.sleep(0.5)
            need(loaded(), "Missing fixture image")
        site.release.refs[p] = site.release.refs["owner-" + p] = reference


def main():
    os.umask(0o077)
    args = cli.arguments(sys.argv[1:])
    need(
        args.command
        in ("plan", "apply", "status", "verify", "sessions", "doctor", "provider"),
        "Forbidden",
    )
    with cli.locked(args.dir):
        site = cli.Site(args.dir)
        kube = cli.Kube(site.s)
        kube.assert_bound(site)
        site.release = Release(site.base, site.s, site.directory)
        fixtures(site)
        if args.command == "plan":
            cli.plan(site, kube)
        elif args.command == "apply":
            cli.apply(site, kube, args.plan)
        elif args.command in ("sessions", "provider"):
            import sessions

            sessions.command(site, kube, args)
        else:
            import diagnostics

            diagnostics.status(site, kube, args.command)


if __name__ == "__main__":
    main()
