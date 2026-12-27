#!/usr/bin/env bash
# No bind mounts, installed home or network. The host only receives code via stdin.
set -euo pipefail
cd "$(dirname "$0")/../.."
provider=${1:?codex or vibe}
case "$provider" in codex|vibe) ;; *) exit 2 ;; esac
image="${2:-mra-session-$provider-base:dev}"
[[ $image =~ ^[a-z0-9][a-zA-Z0-9./:@-]*$ ]] || exit 2
cmd=(docker run --network=none --pull=never -i --rm --read-only --cap-drop=ALL
     --security-opt=no-new-privileges --pids-limit=190 --memory=1g --tmpfs /tmp:rw,mode=1777,size=160m)
for volume in /history /work /input /output /scratch /run/session /opt/session /etc/mistral-vibe; do
    cmd+=(--tmpfs "$volume:rw,uid=1004,gid=1004,mode=0700,size=32m")
done
cmd+=(--entrypoint=/bin/sh "$image" -ec)
testcmd='cd /opt/session && tar -xf - && mkdir mra_sessions && cp context-services/mra_sessions/*.py mra_sessions/ && cp examples/context-runtime/* . && cp managed_config.toml /etc/mistral-vibe/ && cd /work && exec timeout 160 python3 -IBu /opt/session/tests/context_sessions/provider.py'
if [[ "$provider" = codex ]]; then testcmd=${testcmd/python3 /\/usr\/bin\/python3 }; fi
pack() {
    tar -cf - context-services/mra_sessions/*.py examples/context-runtime/*.{py,conf,toml,md} \
       tests/context_pods/{login,vibe_auth}.py tests/context_sessions/provider.py
}
pack | "${cmd[@]}" "$testcmd"
