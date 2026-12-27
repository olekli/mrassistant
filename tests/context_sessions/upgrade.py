"""Rehearse upgrading a populated trial from the previous release, then a staged cutover."""

import argparse
import json
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import RESOURCES
from state import (
    Adapter,
    POLICIES,
    coordinator,
    database,
    deploy,
    new_id,
    request,
    serve,
    sql,
)


def check(root, old, binary, previous, base):
    home = root / "state"
    cli = [binary, "prototype", "--dir", home]
    prior = [old, *cli[1:]]
    adapter, control, publisher = (
        root / name for name in ("adapter", "control", "files")
    )
    for d in (adapter, control, publisher):
        d.mkdir(mode=0o700)
    live = root / "live.toml"
    live.write_text(POLICIES.read_text())
    config = root / "fleet.json"
    options = [
        "--live-policy",
        live,
        "--adapter-dir",
        adapter,
        "--session-tools-dir",
        publisher,
        "--session-control-dir",
        control,
        "--session-policy",
        config,
    ]
    ctx = "prints"
    workspace, generation = new_id(), new_id()
    trial = dict(
        workspace=workspace,
        generation=generation,
        route="pod",
        providers=["codex", "vibe"],
        repository="trial/private",
    )
    config.write_text(json.dumps(dict(version=1, capacity=2, contexts={ctx: trial})))

    def caps():
        data = request(home, dict(op="capabilities"), version=7)["result"]
        return {
            p["name"]: p for p in (data if isinstance(data, list) else data["policies"])
        }

    credentials = [secrets.token_hex(24) for _ in range(2)]

    def initialize(command, grants):
        with patch.object(secrets, "token_hex", side_effect=credentials.copy()):
            return deploy(command, db, container, grants)

    with (
        database(root, disposable=True) as (db, container),
        patch.object(coordinator, "SOCKET", control / "session-control.sock"),
    ):
        runtime = initialize(prior, previous)
        with serve(prior, runtime, *options):
            Adapter(adapter)("seed_settings", descriptions={ctx: "Original"})
            policies = caps()
            assert policies[ctx]["session_route"] == "pod"
        resources = [dict(resource=name, identity=new_id()) for name in RESOURCES[:-2]]
        adoption = dict(
            workspace=workspace,
            generation=generation,
            writer="writer-00",
            replace_repository="trial/private",
            resources=resources,
        )
        install = dict(
            automatic=False,
            paused=True,
            legacy=[k for k in policies if k not in (ctx, "invoices")],
            prepare=[ctx],
            owner="fleet",
            writers=12,
            adopt={ctx: adoption},
        )

        def save():
            config.write_text(
                json.dumps(dict(version=2, capacity=2, installation=install))
            )

        def claim():
            response = coordinator.state(
                dict(op="provision", action=dict(action="claim"))
            )
            assert "error" not in response, response
            return response.get("result")

        save()
        live.write_text(live.read_text().replace("session = false", "session = true"))
        runtime = initialize(cli, base)
        with serve(cli, runtime, *options):
            assert not claim()
            assert caps()[ctx]["session_route"] == "disabled"
            assert "session_route" not in caps()["riverside"]
            assert not (publisher / "codex/prints.sock").exists()
            assert (publisher / "codex/riverside.sock").is_socket()
        install.update(paused=False, prepare=[ctx, "invoices"])
        save()
        with serve(cli, runtime, *options):
            jobs = [claim() for _ in range(2)]
            assert not claim(), jobs
            first = next(j for j in jobs if j["claim"]["workspace"] == workspace)
            assert len(first["observed"]) == 9
            assert (
                sql(
                    container,
                    "SELECT generation FROM pilot.workspaces WHERE context='prints'",
                )
                == generation
            )
            assert (
                sql(
                    container,
                    "SELECT writer FROM pilot.workspace_writers WHERE workspace IS NOT NULL",
                )
                == "writer-00"
            )
        install.update(automatic=True, legacy=[], prepare=[])
        install.pop("adopt")
        save()
        options[4] = "--transfer-dir"
        with serve(cli, runtime, *options):
            assert all(p["session_route"] == "disabled" for p in caps().values())
            assert (
                sql(
                    container,
                    "SELECT count(*) FROM pilot.workspace_intents WHERE desired='active'",
                )
                == "10"
            )
            assert (publisher / "publisher/exports.sock").is_socket()
            assert (
                sql(
                    container,
                    "SELECT workspace FROM pilot.workspaces WHERE context='prints'",
                )
                == workspace
            )
        # Older launchers and manifests cannot restore shared access, even
        # with enrollment paused or by first dropping the automatic flag.
        for automatic, legacy, option, error in (
            (True, ["riverside"], "--transfer-dir", "Shared sessions have retired"),
            (False, [], "--transfer-dir", "Shared sessions have retired"),
            (
                False,
                ["riverside"],
                "--session-tools-dir",
                "Shared sessions have retired",
            ),
            (True, [], "--session-tools-dir", "Shared session sockets have retired"),
        ):
            install.update(automatic=automatic, paused=True, legacy=legacy)
            save()
            options[4] = option
            denied = subprocess.run(
                [*cli, "state-serve", *options],
                env={**os.environ, **runtime},
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert denied.returncode and error in denied.stderr, denied.stderr
            assert (
                sql(
                    container,
                    "SELECT automatic AND NOT paused FROM pilot.workspace_installation",
                )
                == "t"
            )
            assert (
                sql(
                    container,
                    "SELECT count(*) FROM pilot.workspaces WHERE route='legacy'",
                )
                == "0"
            )
        print(
            "Passed trial adoption, staged activation and irreversible retirement of shared routes"
        )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("binary", type=Path)
    p.add_argument("--old", type=Path, required=True)
    p.add_argument("--old-base", type=Path, required=True)
    p.add_argument("--deployment-base", type=Path, required=True)
    args = p.parse_args()
    with tempfile.TemporaryDirectory(prefix="mra-upgrade-") as tmp:
        check(
            Path(tmp),
            args.old.resolve(),
            args.binary.resolve(),
            args.old_base,
            args.deployment_base,
        )
