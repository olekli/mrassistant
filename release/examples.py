"""Generate or check the three non-secret examples using actual operator defaults."""

import argparse
from pathlib import Path
import sys
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy/render"))
from cli import arguments
from site_config import settings


def document(profile):
    options = [
        "init",
        "--profile",
        profile,
        "--node",
        "mra-" + profile,
        "--address",
        "192.168.10.20",
        "--timezone",
        "Etc/UTC",
        "--dir",
        "/var/lib/mrassistant",
        "--release",
        "/opt/mrassistant-images",
        "--release-key",
        "/etc/mrassistant/release.pub",
    ]
    if profile == "existing":
        options.extend(
            [
                "--context",
                "private",
                "--kubeconfig",
                "/etc/mrassistant/kubeconfig",
                "--storage-class",
                "retained-local",
                "--peer",
                "192.168.10.30/32",
                "--api",
                "192.168.10.21",
            ]
        )
    content = yaml.safe_dump(settings(arguments(options)), sort_keys=False)
    return (
        "# Example output of mractl init. Never copy installation identity or keys.\n"
        "# Substitute your node, networks and two private DNS names at init time.\n"
        "# Use the operator commands to stage accounts and optional services.\n"
        + content
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    for profile in ("local", "server", "existing"):
        dst = ROOT / "deploy/examples" / (profile + ".yaml")
        expected = document(profile)
        if args.write:
            dst.write_text(expected)
        elif dst.read_text() != expected:
            sys.exit("Stale deployment example " + profile)
