"""Build separate, clearly identified synthetic subscription images. Disposable lab only."""

from pathlib import Path
import argparse
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy/images"))
import build

p = argparse.ArgumentParser(description=__doc__)
p.add_argument("--out", type=Path, required=True)
p.add_argument("--provider", choices=("codex", "vibe"))
a = p.parse_args()
os.umask(0o077)
out = a.out.resolve()
if ROOT in [out, *out.parents] or out.name != "synthetic":
    p.error("Use a separate synthetic/ directory outside the release")
out.mkdir(mode=0o700, parents=True, exist_ok=True)
arch = build.ARCH[build.platform.machine()]
for provider in [a.provider] if a.provider else ["codex", "vibe"]:
    name = "fixture-" + provider
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        build.context(provider, folder)
        for f in [
            "tests/context_pods/login.py",
            "tests/context_pods/vibe_auth.py",
            "tests/context_sessions/provider.py",
            "tests/context_sessions/fixture_start.py",
        ]:
            shutil.copyfile(ROOT / f, folder / Path(f).name)
            (folder / Path(f).name).chmod(0o644)
        with (folder / "Dockerfile").open("a") as fp:
            fp.write(f"""
FROM {provider} AS {name}
LABEL org.opencontainers.image.title="UNSAFE synthetic test provider" mrassistant.disposable=true
COPY context-services/start.py /opt/session/real_start.py
COPY provider.py /opt/session/provider.py
COPY login.py vibe_auth.py /opt/session/tests/context_pods/
COPY fixture_start.py /opt/session/start.py
WORKDIR /work
""")
        f = out / (name + ".oci.tar")
        subprocess.run(
            [
                "buildctl",
                "build",
                "--frontend",
                "dockerfile.v0",
                "--local",
                "context=" + tmp,
                "--local",
                "dockerfile=" + tmp,
                "--opt",
                "target=" + name,
                "--opt",
                "platform=linux/" + arch,
                "--opt",
                "build-arg:SOURCE_DATE_EPOCH=0",
                "--output",
                "type=oci,name="
                + build.TAG
                + name
                + ":"
                + build.VERSION
                + ",dest="
                + str(f),
            ],
            check=True,
        )
        print(build.inspect(f, name, arch)["ref"], flush=True)
