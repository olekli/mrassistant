#!/bin/bash
# Real Secret Service on a disposable bus, with no network, host home or credentials.
set -euo pipefail
cd "$(dirname "$0")/../.."
image=mrassistant-keyring:gateway-test
target=keyring
if [[ "${SKIP_KEYRING_BUILD:-}" != yes ]]; then
    docker build --target "$target" -t "$image" - < tests/gateway/keyring.Dockerfile
fi
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
root=$scratch/fixtures
mkdir "$root"
# A restrictive host umask can leave tools accessible only to the builder.
# Stage private copies executable by the unprivileged user in this container.
install -m 755 "$1" "$scratch/client"
install -m 755 "$2" "$scratch/gateway"
install -m 755 "$3" "$scratch/traefik"
cp --parents tests/gateway/*.py tests/gateway/keyring-start.sh examples/gateway/{pki,gateway_cluster}.py \
    context-services/mra_sessions/*.py src/{transfer_registry,file_transfer,artifact_stream,gateway_files}.py "$root"
chmod -R a+rX "$root"
# A synthetic browser solely inside this disconnected test container. It
# hands the URL to the loopback issuer fixture without writing to the tty.
printf '%s\n' '#!/bin/sh' 'umask 077' 'printf "%s\n" "$1" > "$HOME/browser-request"' > "$root/browser"
chmod 755 "$root/browser"
docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
    --pids-limit 160 --memory 512m --tmpfs /tmp:rw,noexec,nosuid,nodev,size=96m \
    --mount "type=bind,source=$root,target=/tests,readonly" \
    --mount "type=bind,source=$root/browser,target=/usr/bin/xdg-open,readonly" \
    --mount "type=bind,source=$scratch/client,target=/bin/mrassistant,readonly" \
    --mount "type=bind,source=$scratch/gateway,target=/bin/mrassistant-gateway,readonly" \
    --mount "type=bind,source=$scratch/traefik,target=/bin/traefik,readonly" "$image"
