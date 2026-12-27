"""Journal one offline, repository-bound deploy-key replacement without pushing."""

import json
import re
import secrets
from uuid import UUID

from maintenance import stopped
from repositories import api, verify_account
from sessions import fleet, r
from store import DEPLOY, encode, digest, need, Error
from volumes import Pg, Helper, cleanup
from workloads import STATE, container, mount, pvc
from mra_sessions.git_setup import public, rotated_title
from mra_sessions.common import Fault


class Writer(Helper):
    def __init__(self, site, kube, slot):
        super().__init__(site, kube, r.CONTROL, 61142)
        c = container(
            site, "rekey", "control", ["/usr/bin/tini", "--", "sleep", "300"], uid=61142
        )
        self.pod["containers"] = [c]
        self.pod["volumes"] = [
            dict(name="store", **pvc(fleet.store(slot))),
            dict(name="tmp", emptyDir={"sizeLimit": "8Mi"}),
        ]
        mount(c, "store", "/store")
        mount(c, "tmp", "/tmp")

    def resource(self):
        pod = super().resource()
        pod["metadata"]["labels"]["app"] = "mrassistant-rekey"
        return pod

    def change(self, plan):
        output = self.run(
            "/usr/bin/python3",
            "-IB",
            "-c",
            (DEPLOY / "operations/key_slot.py").read_text(),
            raw=encode(plan),
        )
        try:
            return public(output.decode().strip())
        except Fault:
            raise Error(
                "Deploy key not confirmed. Leave the installation stopped."
            ) from None


def binding(db, slot):
    data = db.sql(
        """SELECT json_build_object('workspace',workspace,'public_key',public_key,
      'repository',repository,'repository_id',repository_id,'deploy_id',deploy_id,'marker',setup_key)
      FROM pilot.workspace_writers WHERE state='ready' AND attempt IS NULL AND writer='"""
        + slot
        + "';"
    )
    need(data, "Require a ready writer with no operation in progress")
    return json.loads(data)


def keys(cfg, row, plan):
    repo = row["repository"]
    name = "ws-" + UUID(row["workspace"]).hex
    need(repo == cfg["owner"] + "/" + name, "Wrong repository mapping")
    data = api(cfg, "repos/" + repo)
    need(
        data["full_name"] == repo
        and data["id"] == row["repository_id"]
        and data["owner"]["id"] == cfg["owner_id"]
        and data["private"] is True
        and data["permissions"]["admin"] is True
        and data["description"] == "mrassistant " + row["marker"]
        and not (data["archived"] or data["mirror"] or data["has_actions"]),
        "Gitea repository identity, visibility or policy changed",
    )
    entries = api(cfg, "repos/" + repo + "/keys?limit=3")
    result = {}
    for entry in entries:
        key = entry["key"].strip()
        need(
            key not in result
            and key in (row["public_key"], plan.get("public"))
            and type(entry["id"]) is int
            and entry["id"] > 0
            and entry["read_only"] is False
            and entry["title"] in (name, rotated_title(name, key)),
            "Unrecognized repository key. Review the binding in Gitea first.",
        )
        expected = (
            row["deploy_id"] if key == row["public_key"] else plan.get("installed")
        )
        need(expected is None or expected == entry["id"], "Deploy key ID changed")
        result[key] = entry["id"]
    need(
        row["public_key"] in result
        or (
            plan.get("installed")
            and result.get(plan.get("public")) == plan["installed"]
        ),
        "No confirmed deploy key",
    )
    return result


def rotate(site, kube, cfg, a):
    slot = a.writer
    need(
        cfg
        and re.fullmatch("writer-[0-9]{2}", slot)
        and int(slot[-2:]) < cfg["writers"],
        "Choose a configured writer slot",
    )
    stopped(site, kube)
    backup = site.state.get("backup", {})
    need(
        backup.get("verified") and backup.get("fence") == site.state["fence"],
        "Verify a fresh backup of this stopped installation first",
    )
    need(not site.state.get("issuer_rotation"), "Finish issuer rotation first")
    verify_account(cfg)
    cleanup(site, kube)
    with Pg(site, kube, STATE, mode="backup").open() as db:
        current = binding(db, slot)
        prior = site.state.get("git_rotation", {})
        row = prior.get("before", current)
        code = digest(
            [site.install, site.state["fence"], backup["id"], slot, row, digest(cfg)]
        )[:16]
        need(not prior or code == prior["code"], "Resume the same deploy-key rotation")
        keys(cfg, row, prior)
        print(
            "Replace the single key for",
            slot,
            "on",
            row["repository"],
            "· repository ID",
            row["repository_id"],
        )
        if not a.accept:
            print("Repeat git rotate --writer", slot, "--accept", code)
            return
        need(code == a.accept, "Recheck rotation details")
        plan = site.state.setdefault(
            "git_rotation",
            dict(
                code=code,
                before=row,
                nonce=secrets.token_hex(16),
                endpoint=dict(
                    version=2,
                    owner=cfg["owner"],
                    host=cfg["address"],
                    port=cfg["port"],
                    host_key=cfg["host_key"],
                ),
            ),
        )
        site.save()
        old = row["public_key"]
        path = "repos/" + row["repository"] + "/keys"
        with Writer(site, kube, slot).open() as runner:
            if "public" not in plan:
                plan["public"] = runner.change(plan)
                site.save()
            replacement = plan["public"]
            confirmed = keys(cfg, row, plan)
            if replacement not in confirmed:
                need("installed" not in plan, "Replacement disappeared from Gitea")
                api(
                    cfg,
                    path,
                    "POST",
                    dict(
                        title=rotated_title(
                            row["repository"].split("/")[1], replacement
                        ),
                        key=replacement,
                        read_only=False,
                    ),
                    201,
                )
                confirmed = keys(cfg, row, plan)
            need(replacement in confirmed, "Replacement key not registered")
            plan["installed"] = confirmed[replacement]
            site.save()
            need(runner.change(plan) == replacement, "Replacement identity changed")
        desired = dict(row, public_key=replacement, deploy_id=plan["installed"])
        if current == row:
            encoded = encode(desired).hex()
            db.sql(
                """BEGIN;
            WITH incoming AS (SELECT convert_from(decode('"""
                + encoded
                + """','hex'),'utf8')::jsonb AS data)
            UPDATE pilot.workspace_writers SET public_key=data->>'public_key', deploy_id=(data->>'deploy_id')::bigint,
            checked_at=now(),retry_at=now(),checking=NULL FROM incoming
            WHERE writer='"""
                + slot
                + """' AND state='ready' AND workspace=(data->>'workspace')::uuid;
            UPDATE pilot.session_reviews SET git_verified=NULL WHERE kind='git' AND state='approved';
            COMMIT;"""
            )
        need(binding(db, slot) == desired, "Database receipt not confirmed")
        if old in keys(cfg, row, plan):
            api(cfg, path + "/" + str(row["deploy_id"]), "DELETE", expected=204)
        need(
            keys(cfg, row, plan) == {replacement: plan["installed"]},
            "Old deploy key still active",
        )
    # Old backup still verifies but no longer covers the replacement key.
    site.state["fence"] = secrets.token_hex(16)
    site.state.pop("git_rotation")
    site.save()
    print(
        "New deploy key verified over pinned SSH. Old key retired. No push performed."
    )
