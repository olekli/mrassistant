"""Install a pinned, precompiled WASI interpreter in the read-only pilot image."""

import hashlib
import io
import platform
import sys
import urllib.request
import zipfile
from pathlib import Path

PYTHON = (
    "https://github.com/brettcannon/cpython-wasi-build/releases/download/"
    "v3.15.3/python-3.15.3-wasi_sdk-33.zip",
    "5c16423350e8ea3fc91d197ba17a3bff79e3ff17e4378c8e47f8f69be277ae09",
)
WHEELS = {
    "x86_64": (
        "https://files.pythonhosted.org/packages/37/86/"
        "b15ec450e98047a9a468f6c883ebe3fba259ea6ddd2503f20aa450c3e957/"
        "wasmtime-51.0.0-py3-none-manylinux1_x86_64.whl",
        "cb4a48bae3de3c0ca99a67e05debbe4bfe48bea7f25ac71ee42fb3fd681ef93c",
    ),
    "aarch64": (
        "https://files.pythonhosted.org/packages/71/a3/"
        "44a3ece3508bd475c20932bb5a7574126c9b68b1a2c41055c53f38b5c1e5/"
        "wasmtime-51.0.0-py3-none-manylinux2014_aarch64.whl",
        "4c1ea115c98b1b0fe6dca5f7feb72691ec570fd153a6f9402920233118cacadb",
    ),
}


def verified(pin, local=None):
    url, digest = pin
    if local:
        raw = Path(local).read_bytes()
    else:
        with urllib.request.urlopen(url, timeout=120) as response:
            raw = response.read(32 * 1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError(f"Checksum mismatch for {url}")
    return zipfile.ZipFile(io.BytesIO(raw))


def install(target, wheel=None, archive=None):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import upload_python

    target = Path(target).resolve()
    target.mkdir()
    with verified(WHEELS[platform.machine()], wheel) as package:
        package.extractall(target)
    sys.path.insert(0, str(target))
    import wasmtime

    with verified(PYTHON, archive) as package:
        for name in package.namelist():
            if name.startswith("lib/") or name == "LICENSE":
                package.extract(name, target)
        module = wasmtime.Module(upload_python._engine(wasmtime), package.read("python.wasm"))
        (target / "python.cwasm").write_bytes(module.serialize())


if __name__ == "__main__":
    install(*sys.argv[1:])
