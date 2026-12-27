FROM rust:1.88-bookworm@sha256:af306cfa71d987911a781c37b59d7d67d934f49684058f96cf72079c3626bfe0 AS rust-target
FROM --platform=$BUILDPLATFORM rust:1.88-bookworm@sha256:af306cfa71d987911a781c37b59d7d67d934f49684058f96cf72079c3626bfe0 AS build
ARG BUILDARCH
ARG TARGETARCH
COPY deploy/images/rust.sh /rust.sh
RUN --mount=from=rust-target,source=/usr/local/rustup/toolchains,target=/target-rust \
    sh /rust.sh prepare
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
COPY src src
COPY examples/prototype/context-policy.toml examples/prototype/sample_mail.json examples/prototype/pilot.py examples/prototype/
COPY examples/pilot/connect.py examples/pilot/gateway.py examples/pilot/context_session.py examples/pilot/attachment_downloads.py examples/pilot/uploads.py examples/pilot/upload_browser.py examples/pilot/flatten_attachments.py examples/pilot/default-contexts.toml examples/pilot/
COPY examples/pilot/macos_launcher.py examples/pilot/mrassistant.icns examples/pilot/
RUN --mount=type=cache,id=state-cargo,target=/usr/local/cargo/registry \
    --mount=type=cache,id=state-target,target=/src/target \
    sh /rust.sh build mrassistant mrassistant /mrassistant --features prototype-server

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS decoder
COPY examples/pilot/install_upload_python.py examples/pilot/upload_python.py /build/
RUN python3 -IB /build/install_upload_python.py /opt/upload-python

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS application
ENV HOME=/tmp LANG=C.UTF-8 PYTHONDONTWRITEBYTECODE=1
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ca-certificates isync notmuch msmtp poppler-utils tini tzdata util-linux && \
    rm -rf /var/lib/apt/lists/* && groupadd -g 1004 mra && useradd --uid 1004 --gid 1004 --home-dir /tmp mra
WORKDIR /opt/pilot
COPY --from=build /mrassistant /usr/local/bin/mrassistant
COPY --from=decoder /opt/upload-python /opt/upload-python
COPY src/mail_retention.py src/imap_seen.py src/usage_exec.py src/
COPY examples/pilot/*.py examples/pilot/
USER 1004:1004
RUN mrassistant prototype --help >/dev/null && mrassistant file-runtime --help >/dev/null && \
    mbsync --version && notmuch --version && msmtp --version >/dev/null && \
    test -x /usr/bin/pdftotext && test -x /usr/bin/prlimit && \
    python3 -IB -c 'import sys; sys.path.insert(0,"/opt/pilot/examples/pilot"); import upload_python; assert upload_python.run(b"abc", "print(data.hex())")["text"].strip() == "616263"' && \
    python3 -IB examples/pilot/worker.py --help >/dev/null && \
    python3 -IB examples/pilot/submission.py --help >/dev/null
ENTRYPOINT ["/usr/bin/tini","--","/usr/local/bin/mrassistant"]
CMD ["--help"]
