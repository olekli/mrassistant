"""Fixed entry point shared by explicitly scoped container images."""

import os
import resource
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mra_sessions.common import Fault, event, require


def main(args):
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    require(args)
    action = args[0]
    if action == "admin":
        from mra_sessions.owner import admin

        return admin(args[1:])
    require(len(args) == 1)
    if action == "owner":
        from mra_sessions.owner import serve

        return serve()
    if action == "provisioner":
        from mra_sessions.provisioner import serve

        return serve()
    if action == "git-setup":
        from mra_sessions.git_setup import serve

        return serve()
    if action == "manager":
        from mra_sessions.manager import serve

        return serve()
    if action == "coordinator":
        from mra_sessions.coordinator import serve

        return serve()
    if action == "git":
        from mra_sessions.git_sync import serve

        return serve()
    if action == "mcp":
        from workspace import mcp

        return mcp()
    if action == "vibe-bridge":
        from vibe_bridge import bridge

        return bridge()
    from runtime import run

    return run(action)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Fault as problem:
        event(problem.reason)
        raise SystemExit(1) from None
    except Exception:
        event("service_unavailable")
        raise SystemExit(1) from None
