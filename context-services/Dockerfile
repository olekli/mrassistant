FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS base
ENV PYTHONDONTWRITEBYTECODE=1 LANG=C.UTF-8 TERM=xterm-256color HOME=/tmp/home
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      ca-certificates tini git python3-cryptography python3-websocket python3-websockets && \
    rm -rf /var/lib/apt/lists/* && groupadd -g 1004 context && \
    useradd --uid 1004 --gid 1004 --home-dir /tmp/home context && install -d /opt/session
WORKDIR /opt/session
ENTRYPOINT ["/usr/bin/tini","--","/usr/bin/python3","-IBu","/opt/session/start.py"]

FROM base AS runtime
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    bash curl tmux ncurses-term poppler-utils file libatomic1 less unzip jq python3-venv patch && \
    rm -rf /var/lib/apt/lists/* && install -d /work /history /input /output /scratch /run/session
WORKDIR /work

FROM runtime AS codex-base
COPY deploy/images/codex.py /tmp/install-codex.py
RUN /usr/local/bin/python3 -IB /tmp/install-codex.py && test "$(codex --version)" = "codex-cli 0.172.0"
ENV MRA_PROVIDER=codex
USER 1004:1004

FROM runtime AS vibe-base
COPY deploy/images/vibe.txt /tmp/requirements.txt
RUN python3 -m pip install --disable-pip-version-check --only-binary=:all: --require-hashes --no-cache-dir -r /tmp/requirements.txt && \
    python3 -IB -c 'from importlib.metadata import version; assert version("mistral-vibe") == "3.2.7"; import vibe.setup.auth._oidc_service' && vibe --version
ENV MRA_PROVIDER=vibe
USER 1004:1004
ENTRYPOINT ["/usr/bin/tini","--","/usr/local/bin/python3","-IBu","/opt/session/start.py"]

FROM base AS control
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends openssh-client && \
    rm -rf /var/lib/apt/lists/* && groupadd -g 61142 checkpoint && \
    useradd --uid 61142 --gid 61142 --home-dir /nonexistent checkpoint
COPY --chmod=0555 context-services/askpass.sh /opt/session/askpass.sh
COPY context-services/mra_sessions /opt/session/mra_sessions/
COPY context-services/start.py examples/pilot/session_mcp.py examples/pilot/draft_rules.py /opt/session/
USER 1004:1004

FROM codex-base AS codex
COPY context-services/mra_sessions/__init__.py context-services/mra_sessions/common.py context-services/mra_sessions/identity.py context-services/mra_sessions/owner.py context-services/mra_sessions/allowance.py context-services/mra_sessions/providers.py context-services/mra_sessions/checkpoints.py /opt/session/mra_sessions/
COPY context-services/start.py examples/context-runtime/ /opt/session/

FROM vibe-base AS vibe
COPY context-services/mra_sessions/__init__.py context-services/mra_sessions/common.py context-services/mra_sessions/identity.py context-services/mra_sessions/owner.py context-services/mra_sessions/allowance.py context-services/mra_sessions/providers.py context-services/mra_sessions/checkpoints.py /opt/session/mra_sessions/
COPY context-services/start.py examples/context-runtime/ /opt/session/
COPY examples/context-runtime/managed_config.toml /etc/mistral-vibe/managed_config.toml

FROM codex-base AS owner-codex
COPY context-services/mra_sessions/__init__.py context-services/mra_sessions/common.py context-services/mra_sessions/identity.py context-services/mra_sessions/owner.py context-services/mra_sessions/allowance.py context-services/mra_sessions/providers.py /opt/session/mra_sessions/
COPY context-services/start.py /opt/session/
WORKDIR /opt/session
CMD ["owner"]

FROM vibe-base AS owner-vibe
COPY context-services/mra_sessions/__init__.py context-services/mra_sessions/common.py context-services/mra_sessions/identity.py context-services/mra_sessions/owner.py context-services/mra_sessions/allowance.py context-services/mra_sessions/providers.py /opt/session/mra_sessions/
COPY context-services/start.py /opt/session/
WORKDIR /opt/session
CMD ["owner"]
