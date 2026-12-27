# Disposable Linux desktop for exercising the real Secret Service. No user bus.
FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e AS keyring
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ca-certificates dbus-daemon gnome-keyring libsecret-tools python3-cryptography \
    python3-requests python3-websocket python3-yaml && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 11001 --home-dir /tmp/home --no-create-home desktop
USER 11001
ENV HOME=/tmp/home
WORKDIR /tests
ENTRYPOINT ["dbus-run-session", "--", "/bin/sh", "/tests/tests/gateway/keyring-start.sh"]
