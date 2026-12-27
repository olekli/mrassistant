# Build the production service. The loopback-only rehearsal feature is never enabled.
FROM rust:1.88-bookworm@sha256:af306cfa71d987911a781c37b59d7d67d934f49684058f96cf72079c3626bfe0 AS rust-target
FROM --platform=$BUILDPLATFORM rust:1.88-bookworm@sha256:af306cfa71d987911a781c37b59d7d67d934f49684058f96cf72079c3626bfe0 AS build
ARG BUILDARCH
ARG TARGETARCH
COPY deploy/images/rust.sh /rust.sh
RUN --mount=from=rust-target,source=/usr/local/rustup/toolchains,target=/target-rust \
    sh /rust.sh prepare
WORKDIR /src
COPY inference-broker/Cargo.toml inference-broker/Cargo.lock ./
COPY inference-broker/src src
RUN --mount=type=cache,id=inference-broker-cargo,target=/usr/local/cargo/registry \
    --mount=type=cache,id=inference-broker-target,target=/src/target \
    sh /rust.sh build inference-broker inference-broker /inference-broker

FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e AS runtime
COPY --from=build /inference-broker /runtime/inference-broker
RUN ldd /runtime/inference-broker | awk '/=> \// { print $3 } /^[[:space:]]*\// { print $1 }' \
        | xargs -r cp -L --parents -t /runtime
FROM scratch
COPY --from=runtime /runtime/ /
USER 65532:65532
EXPOSE 8443
ENTRYPOINT ["/inference-broker"]
CMD ["/etc/inference/policy.toml"]
