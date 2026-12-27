"""Convert a signed-inventory provider image to a private Docker test stream.

The Docker test helper overlays only the current application source and fixtures.
Do not distribute the resulting images. Redirect stdout to docker image load.
"""

import argparse
import io
import json
from pathlib import Path
import platform
import re
import sys
import tarfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy/render"))
from bundle import verify, build
from store import need


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("public_key", type=Path)
    parser.add_argument("role", choices=("codex", "vibe"))
    parser.add_argument("--run", default="", help="Optional isolated test run suffix")
    args = parser.parse_args()
    if args.run and not re.fullmatch("[a-f0-9]{16}", args.run):
        parser.error("Expected a 16-character hexadecimal run ID")
    suffix = "-" + args.run if args.run else ""
    need(not sys.stdout.isatty(), "Redirect the image to the Docker importer")
    file = args.folder / (args.role + ".oci.tar")
    inventory = verify(args.public_key.read_bytes(), args.folder / "release.json")
    actual = build.inspect(file, args.role, build.ARCH[platform.machine()])
    need(
        all(inventory["images"][args.role][k] == v for k, v in actual.items()),
        "Mismatched provider image",
    )

    def blob(ref):
        return "blobs/sha256/" + ref.split(":")[1]

    with (
        tarfile.open(file, "r:") as source,
        tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as stream,
    ):
        manifest = json.load(source.extractfile(blob(actual["ref"].split("@")[1])))
        paths = []
        for item in [manifest["config"], *manifest["layers"]]:
            path = blob(item["digest"])
            paths.append(path)
            if path in paths[:-1]:
                continue
            member = source.getmember(path)
            need(member.isfile(), "Expected a plain content blob")
            stream.addfile(member, source.extractfile(member))
        raw = json.dumps(
            [
                dict(
                    Config=paths[0],
                    Layers=paths[1:],
                    RepoTags=[
                        "mrassistant-lab-"
                        + args.role
                        + ":"
                        + actual["sha256"][:16]
                        + suffix
                    ],
                )
            ]
        ).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(raw)
        stream.addfile(info, io.BytesIO(raw))


if __name__ == "__main__":
    main()
