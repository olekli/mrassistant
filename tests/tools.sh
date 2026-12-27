#!/bin/bash
# Linux test tools. Never targets a real cluster or writes to a host toolchain.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
dest=${1:?Choose a new absolute Linux test tools directory outside the source}
[[ $dest = /* && ! -e $dest && ! -L $dest && $(uname -s) = Linux ]]
case "$(uname -m)" in
 aarch64)
    arch=arm64
    traefik=ac7011bf8418f5024730a1306d9f28ab099c65462906e598226d9a8abfe4bdb7
    envtest=2d72ee985a8e262a3c57dc9f7f0fd891f6a8c7bf7ebaa2db6dc6d8eac8ae28181afe51c1f368b67756cdb40b10de9b205609e1726e5f27f7c6d824dd9c6649ac
    ;;
 x86_64)
    arch=amd64
    traefik=15d07937d366abeea2bf99b30e4d4ae8886dc95db938c61a38f28d74a47fc9d4
    envtest=ea743186c8a799f5cf8faf16969f86189d003cb7d130e0ac4b58789f1e5748dcf30ebe91c837a10d5ac415383da3e10b9e64d65785c938c23e739781cfb76f08
    ;;
 *) echo 'Need an ARM64 or AMD64 Linux runner' >&2; exit 1 ;;
esac
mkdir -m700 "$dest"
fetch_test_tool() {
    curl -fsSL --retry 3 --max-time 480 --proto '=https' --proto-redir '=https' "$1" -o "$dest/$2"
}
fetch_test_tool "https://github.com/traefik/traefik/releases/download/v3.6.7/traefik_v3.6.7_linux_$arch.tar.gz" traefik.tgz
fetch_test_tool "https://github.com/kubernetes-sigs/controller-tools/releases/download/envtest-v1.36.2/envtest-v1.36.2-linux-$arch.tar.gz" envtest.tgz
printf '%s  %s\n' "$traefik" "$dest/traefik.tgz" | sha256sum --strict -c -
printf '%s  %s\n' "$envtest" "$dest/envtest.tgz" | sha512sum --strict -c -
tar -xzf "$dest/traefik.tgz" -C "$dest" traefik
tar -xzf "$dest/envtest.tgz" -C "$dest" controller-tools/envtest
python3 -IB examples/pilot/install_upload_python.py "$dest/wasi"
printf 'Ready. Set MRA_TEST_TOOLS=%q for the full check.\n' "$dest"
