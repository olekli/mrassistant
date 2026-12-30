"""Install and operate one private mrassistant instance on a selected Linux node."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from store import Error, locked, need, ROOT

sys.path.insert(0, str(ROOT / "deploy/operations"))
from bundle import Release
from cluster import Kube
from site_config import Site, initialize
from reconcile import plan, apply


def arguments(argv):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--dir",
        type=Path,
        default=argparse.SUPPRESS,
        help="Protected operator directory",
    )
    common.add_argument(
        "--release",
        type=Path,
        default=argparse.SUPPRESS,
        help="Directory containing the signed release.json",
    )
    root = argparse.ArgumentParser(description=__doc__, prog="mractl", parents=[common])
    commands = root.add_subparsers(dest="command", required=True)

    def command(name, about):
        return commands.add_parser(name, help=about, parents=[common])

    p = command("init", "Create an installation identity without modifying Kubernetes")
    p.add_argument("--profile", choices=["local", "server", "existing"], required=True)
    p.add_argument(
        "--release-key",
        type=Path,
        required=True,
        help="Independently obtained release verification key",
    )
    p.add_argument("--node", required=True)
    p.add_argument("--address", required=True, help="Node InternalIP")
    p.add_argument("--timezone", default="Etc/UTC")
    p.add_argument("--origin", default="https://assistant.test")
    p.add_argument("--issuer", default="https://login.test")
    p.add_argument("--password-file", type=Path)
    p.add_argument("--tls-dir", type=Path)
    p.add_argument("--external-owner", metavar="UUID")
    p.add_argument("--issuer-ip")
    p.add_argument("--kubeconfig", type=Path)
    p.add_argument("--context")
    p.add_argument("--storage-class")
    p.add_argument(
        "--peer", action="append", help="Private existing ingress CIDR, repeatable"
    )
    p.add_argument("--api")
    p.add_argument("--api-port", type=int, default=6443)
    p.add_argument("--dns", default="10.43.0.10")
    p.add_argument("--pod-cidr", default="10.42.0.0/16")
    p.add_argument("--service-cidr", default="10.43.0.0/16")
    p.add_argument("--gateway-ip", default="10.43.0.80")
    p.add_argument("--frontend-ip", default="10.43.0.81")
    command("route", "Generate private systemd frontend units for review")
    import mail

    mail.options(
        command("mail", "Configure IMAPS, inspect the first pull and activate mail")
    )
    import sessions, connectors

    import observer

    import models

    models.options(command)
    observer.options(command)
    connectors.options(command)
    import task_mirror

    task_mirror.options(command)
    sessions.options(command)
    import repositories

    repositories.options(command)
    import rotation

    rotation.options(command)
    import probe

    probe.options(command)
    command("check", "Read-only compatibility checks")
    p = command(
        "images", "Verify or import signed OCI archives on the selected K3s node"
    )
    p.add_argument("operation", choices=["verify", "import"])
    p.add_argument(
        "--containerd-socket",
        type=Path,
        help="Local containerd 2 socket on an existing cluster node (requires ctr and crictl)",
    )
    command("plan", "Review changes and run server-side dry runs")
    p = command("apply", "Apply a reviewed plan, resuming after interruptions")
    p.add_argument("--plan", required=True)
    command("verify", "Check deployment readiness and the public HTTPS contract")
    command("status", "Show installed capabilities and health")
    command("doctor", "Show a redacted diagnostic report")
    command("connection", "Display desktop setup details and the CA fingerprint")
    import maintenance

    maintenance.command_options(command)
    import removal

    removal.options(command)
    import recover

    recover.options(command)
    a = root.parse_args(argv)
    a.dir = (
        getattr(a, "dir", Path.home() / ".config/mrassistant-server")
        .expanduser()
        .absolute()
    )
    a.release = getattr(a, "release", None)
    if a.command == "init" and not a.release:
        root.error("init requires --release")
    return a


def run(a):
    if a.command == "init":
        return initialize(a.dir, a, Kube)
    with locked(a.dir):
        site = Site(a.dir, a.release)
        if a.command == "connection":
            return site.connection()
        kube = Kube(site.s)
        kube.assert_bound(site)
        site.release = Release(site.base, site.s, site.directory)
        if a.command == "probe":
            import probe

            return probe.run(site, kube, a)
        if a.command == "rotate":
            import rotation

            return rotation.run(site, kube, a)
        if a.command in ("sessions", "provider", "restrict"):
            import sessions

            return sessions.command(site, kube, a)
        if a.command == "git":
            import repositories

            return repositories.command(site, kube, a)
        if a.command == "models":
            import models

            return models.command(site, kube, a)
        if a.command == "fetchmail":
            import observer

            return observer.command(site, kube, a)
        if a.command in ("smtp", "account"):
            import connectors

            return connectors.command(site, kube, a)
        if a.command == "todoist":
            import task_mirror

            return task_mirror.command(site, kube, a)
        if a.command == "mail":
            import mail

            return mail.command(site, kube, a)
        if a.command in ("restore", "recover"):
            import recover

            return getattr(recover, a.command)(site, kube, a)
        if a.command == "uninstall":
            import removal

            return removal.run(site, kube, a)
        if a.command == "route":
            from route import units

            return units(site)
        if a.command == "images":
            if a.operation == "verify":
                site.release.verify_images()
                print("Verified", len(site.release.roles), "archives")
            else:
                kube.local_node(site, a.containerd_socket)
                site.release.import_images(a.containerd_socket)
        elif a.command == "check":
            kube.check(site)
        elif a.command == "plan":
            plan(site, kube)
        elif a.command == "apply":
            apply(site, kube, a.plan)
        elif a.command in ("verify", "status", "doctor"):
            from diagnostics import status

            status(site, kube, a.command)
        else:
            import maintenance

            maintenance.run(site, kube, a)


def main():
    os.umask(0o077)
    try:
        run(arguments(sys.argv[1:]))
    except Error as e:
        sys.exit("mractl · " + str(e))
    except FileNotFoundError as e:
        sys.exit("mractl · Missing path or required command " + str(e.filename))
    except subprocess.CalledProcessError as e:
        sys.exit(
            f"mractl · {Path(e.cmd[0]).name} failed ({e.returncode}). Check prerequisites and permissions."
        )
    except (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired) as e:
        sys.exit(
            "mractl · "
            + type(e).__name__
            + ". Check the configuration, required binaries, permissions and release files."
        )


if __name__ == "__main__":
    main()
