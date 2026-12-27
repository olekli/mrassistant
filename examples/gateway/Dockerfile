# The gateway needs only a Rust compiler, CA roots and public Rust packages.
FROM rust:1.88-bookworm@sha256:af306cfa71d987911a781c37b59d7d67d934f49684058f96cf72079c3626bfe0 AS rust-target
FROM --platform=$BUILDPLATFORM rust:1.88-bookworm@sha256:af306cfa71d987911a781c37b59d7d67d934f49684058f96cf72079c3626bfe0 AS build
ARG BUILDARCH
ARG TARGETARCH
COPY deploy/images/rust.sh /rust.sh
RUN --mount=from=rust-target,source=/usr/local/rustup/toolchains,target=/target-rust \
    sh /rust.sh prepare
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
COPY src/main.rs src/main.rs
COPY src/transport src/transport
RUN --mount=type=cache,id=mrassistant-gateway-cargo,target=/usr/local/cargo/registry \
    --mount=type=cache,id=mrassistant-gateway-target,target=/src/target \
    sh /rust.sh build mrassistant mrassistant-gateway /gateway --features gateway

FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=build /gateway /usr/local/bin/mrassistant-gateway
USER 1004:1004
RUN mrassistant-gateway serve --help >/dev/null && mrassistant-gateway bridge --help >/dev/null
ENTRYPOINT ["/usr/local/bin/mrassistant-gateway"]
