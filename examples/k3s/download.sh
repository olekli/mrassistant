#!/bin/sh
# Fetch and verify the inputs. Installation is a separate operator action.
set -eu
umask 077
if [ "$#" -ne 1 ]; then echo "Supply a new download directory" >&2; exit 2; fi
case "$(uname -m)" in
 aarch64)
  binary=k3s-arm64
  archive=k3s-airgap-images-arm64.tar.zst
  hash=dff6dde891bb7f08b23b78380e000514688c02253843a3790e3ea917ddb1c233
  airgap=896066f0ed87c568a1e21276fa561a73a113813ac5715d53ef6076135aba463f ;;
 x86_64)
  binary=k3s
  archive=k3s-airgap-images-amd64.tar.zst
  hash=6f549a6b19f92a3626de9490ac63ae5286504e42de05aca58de85a7d95ac0ae8
  airgap=f4d8b877350eac327e5851826317efc9e884339d558bc842d28a112f4230b3e6 ;;
 *) echo "Unsupported node architecture" >&2; exit 1 ;;
esac
test "$(uname -s)" = Linux
mkdir -- "$1"
cd "$1"
tag=v1.36.8%2Bk3s1
fetch() {
  curl --proto '=https' --proto-redir '=https' --fail --location --retry 3 --silent --show-error --output "$2" "$1"
  printf '%s  %s\n' "$3" "$2" | sha256sum --check
}
base="https://github.com/k3s-io/k3s/releases/download/$tag"
fetch "https://raw.githubusercontent.com/k3s-io/k3s/$tag/install.sh" install.sh 46177d4c99440b4c0311b67233823a8e8a2fc09693f6c89af1a7161e152fbfad
fetch "$base/$binary" k3s "$hash"
fetch "$base/$archive" "$archive" "$airgap"
echo "Verified K3s v1.36.8+k3s1. Review install.sh and your firewall before installation."
