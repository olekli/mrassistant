FROM debian:bookworm-slim@sha256:8fc23199a66929a35c183c2592c022cd5a99f07fd512fc0e1b9cee4b7329fe2c
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    python3 python3-argon2 && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/identity
COPY deploy/identity/server.py examples/gateway/register_hydra.py ./
USER 1004:1004
RUN python3 -IB -c 'from argon2 import PasswordHasher'
ENTRYPOINT ["python3","-IBu","/opt/identity/server.py"]
