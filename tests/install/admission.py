"""Non-persistent admission checks against an enrolled, idle installation."""

from copy import deepcopy
from pathlib import Path
import sys
import json
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy/render"))
import cli
from store import need, encode
import sessions
from sessions import r, fleet
from maintenance import query
from workspace_store import Archive
from mra_sessions import pod


def test(site, k):
    workspace = query(
        k,
        "SELECT workspace FROM pilot.workspaces WHERE route='pod' ORDER BY workspace LIMIT 1",
    )
    app = k.get("deployment", r.MANAGER, r.CONTROL)
    refs = app["spec"]["template"]["spec"]["volumes"]
    source = next(v["configMap"]["name"] for v in refs if "configMap" in v)
    cfg = json.loads(k.get("ConfigMap", source, r.CONTROL)["data"]["manager.json"])
    active = next(iter(cfg["images"]))
    cfg["workspaces"] = {workspace: [active]}
    candidate = pod.template(
        cfg, dict(workspace=workspace, provider=active, lease=str(uuid4()))
    )

    def dry(spec, actor=None, deny=True):
        args = ["--as", actor] if actor else []
        r = k.cmd(
            *args, "create", "--dry-run=server", "-f", "-", raw=encode(spec), quiet=True
        )
        if deny:
            need(
                r.returncode != 0
                and (b"denied" in r.stderr or b"forbidden" in r.stderr.lower()),
                "Admission did not enforce an expected rejection",
            )
        else:
            need(r.returncode == 0, "Positive admission check failed")

    dry(candidate, fleet.MANAGER, False)
    dry(candidate)
    for change in (
        lambda p: p.update(hostUsers=True),
        lambda p: p.update(automountServiceAccountToken=True),
        lambda p: p["containers"][0].update(command=["/bin/true"]),
        lambda p: p["containers"][0].update(image=site.release.refs["application"]),
        lambda p: p["containers"][0].update(
            env=[dict(name="SHOULD_FAIL", value="test")]
        ),
        lambda p: p["volumes"][0]["persistentVolumeClaim"].update(
            claimName="unrelated"
        ),
        lambda p: p.update(nodeSelector={"kubernetes.io/hostname": "wrong-node"}),
        lambda p: p.update(activeDeadlineSeconds=28800),
        lambda p: p.update(initContainers=[dict(p["containers"][0], name="ignored")]),
    ):
        trial = deepcopy(candidate)
        change(trial["spec"])
        dry(trial, fleet.MANAGER)
    archive = Archive(site, k, pod.namespace(workspace), "workspace").resource()
    dry(archive, None, False)
    dry(archive, fleet.MANAGER)
    archive["spec"]["containers"][0]["command"] = ["/bin/true"]
    dry(archive)
    print(
        "Verified terminal and offline admission, negative controls and manager isolation"
    )


if __name__ == "__main__":
    s = cli.Site(Path(sys.argv[1]).absolute())
    k = cli.Kube(s.s)
    k.assert_bound(s)
    s.release = cli.Release(s.base, s.s, s.directory)
    test(s, k)
