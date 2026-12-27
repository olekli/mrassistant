"""Upgrade and image rollback checks. Never run reverse SQL migrations."""

import re
from store import need, digest, obj


def number(version):
    v = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:-rc\.(\d+))?", version)
    need(v, "Unrecognized release series")
    return (*map(int, v.groups()[:3]), int(v.group(4) or 2**31))


def match_data(old, candidate, installed):
    need(candidate["platform"] == old["platform"], "Moving platforms requires recovery")
    need(
        installed <= candidate["schema"],
        "A newer schema requires a matched backup restore",
    )
    if old.get("migrations"):
        need(
            old["migrations"][str(installed)]
            == candidate["migrations"][str(installed)],
            "Migration history differs at the installed schema",
        )
    if old.get("storage"):
        need(
            old["storage"] == candidate["storage"],
            "Follow the backing store migration instructions first",
        )


def check(site, *, rollback=False, planning=False):
    installed = site.state.get("schema")
    if not installed:
        need(not rollback, "No running release to roll back")
        return False
    last = obj(site.base / "last-applied.json")
    old = last["release"]
    d = site.release.data
    need(
        digest(old) == site.state["release"] and old["schema"] == installed,
        "Last-applied release and operator journal differ. Complete interrupted reconciliation.",
    )
    match_data(old, d, installed)
    previous = site.state.get("previous", {})
    prior = previous.get("release") == site.release.id
    downgrade = number(d["version"]) < number(old["version"])
    if rollback:
        need(
            prior
            and previous.get("verified")
            and previous.get("site") == digest(site.s)
            and last["site"] == site.s,
            "Only the previous verified release with unchanged settings can be selected",
        )
        need(
            d["schema"] == installed
            and old.get("storage") == d["storage"]
            and old.get("migrations") == d["migrations"]
            and old.get("protocol") == d["protocol"],
            "Incompatible persistence or protocol. Restore a verified snapshot to empty storage instead.",
        )
        for role in ["postgres", "hydra", "vibe", "codex", "owner-vibe", "owner-codex"]:
            if role in site.release.roles:
                need(
                    old["images"][role]["ref"] == d["images"][role]["ref"],
                    "Provider or database format may have changed. Restore a matched snapshot.",
                )
    elif not planning:
        need(
            not downgrade and not prior,
            "Use rollback with the previously verified operator. A schema downgrade requires restore.",
        )
    # A rebuilt or re-signed inventory can have the same version string.
    # Require the same stopped upgrade path whenever the release changed.
    return site.release.id != site.state["release"]


def record(site):
    site.state["verified"] = {"release": site.release.id, "site": digest(site.s)}
    site.save()


def replace(site):
    if site.state.get("release") and site.release.id != site.state["release"]:
        proof = site.state.get("verified", {})
        site.state["previous"] = dict(
            release=site.state["release"],
            schema=site.state["schema"],
            version=site.state.get("versionName"),
            verified=proof.get("release") == site.state["release"],
            site=proof.get("site"),
        )
        site.state.pop("verified", None)
