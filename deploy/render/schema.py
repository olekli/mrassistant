"""Regenerate the public JSON schema from the typed settings."""

import json
from pathlib import Path


def shape(**fields):
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


def choices(*names):
    return {"type": "string", "enum": list(names)}


def text(pattern):
    return {"type": "string", "maxLength": 255, "pattern": "^" + pattern + "$"}


def count(low, high):
    return {"type": "integer", "minimum": low, "maximum": high}


def vector(field, limit):
    return {"type": "array", "items": field, "maxItems": limit, "uniqueItems": True}


ip = text(r"[0-9.]+")
cidr = text(r"[0-9.]+/[0-9]+")
domain = text(r"[a-z0-9][a-z0-9.-]{0,250}[a-z0-9]")
dns = text(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
absolute = text(r"/[a-zA-Z0-9_. /-]+")
url = text(r"https://[a-z0-9.-]+")
flag = {"type": "boolean"}
schema = shape(
    version={"const": 1},
    profile=choices("local", "server", "existing"),
    cluster=shape(
        kubeconfig=absolute,
        context=text(r"[A-Za-z0-9_@./:-]+"),
        storageClass=domain,
        podCIDR=cidr,
        serviceCIDR=cidr,
        dns=ip,
        api=ip,
        apiPort=count(1, 65535),
        gateway=ip,
        frontend=ip,
    ),
    node=shape(name=domain, address=ip, timezone=text(r"[a-zA-Z0-9_+./-]+")),
    desktop=shape(
        origin=url,
        issuer=url,
        identity=choices("bundled", "external"),
        issuerIP=ip,
        frontendAccess=choices("local", "private", "passthrough"),
        peers=vector(cidr, 16),
        tls=choices("generated", "supplied"),
    ),
    mail=shape(
        primary=choices("disabled", "preview", "active"),
        writeSeen=flag,
        smtp=choices("disabled", "enabled"),
        extra=vector(dns, 32),
        emailMe=flag,
        fetchmail=choices("disabled", "enabled"),
    ),
    models=shape(
        background=choices("off", "broker"), embeddings=choices("disabled", "enabled")
    ),
    todoist=choices("disabled", "configured"),
    strictContexts=vector(text(r"[a-z][a-z0-9_-]{0,31}"), 32),
    sessions=shape(
        providers=vector(choices("codex", "vibe"), 2),
        capacity=count(1, 8),
        launchHold=flag,
    ),
    git=shape(mode=choices("disabled", "paused", "review", "automatic")),
    storage=shape(
        stateGiB=count(1, 1024),
        mailGiB=count(1, 8192),
        identityGiB=count(1, 128),
        filesGiB=count(1, 8192),
    ),
)
schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"

if __name__ == "__main__":
    (Path(__file__).resolve().parents[1] / "schema/site-v1.json").write_text(
        json.dumps(schema, indent=2) + "\n"
    )

hex64 = text(r"[0-9a-f]{64}")
pin = shape(
    ref=text(r"local\.mrassistant\.invalid/[a-z0-9-]+@sha256:[a-f0-9]{64}"),
    sha256=hex64,
    inputs=hex64,
    bytes=count(1, 2**44),
)
protocol = shape(min=count(1, 1024), max=count(1, 1024))
semver = text(r"[0-9]+\.[0-9]+\.[0-9]+[-a-zA-Z0-9.]*")


def mapping(key, field):
    return dict(
        type="object",
        minProperties=1,
        propertyNames=text(key),
        additionalProperties=field,
    )


release = shape(
    version=semver,
    format={"const": 1},
    platform=choices("linux/amd64", "linux/arm64"),
    images=mapping("[a-z0-9-]+", pin),
    protocol=protocol,
    desktop=shape(min=semver, max=semver, gateway=protocol),
    storage=shape(postgres=count(16, 16), workspace=count(1, 1), backup=count(1, 1)),
    cluster=shape(minimum=text(r"1\.\d+"), rehearsal=vector(text(r"[a-z0-9.+-]+"), 32)),
    schema=count(1, 999),
    migrations=mapping("[0-9]+", hex64),
    templates=mapping("[a-zA-Z0-9._/-]+", hex64),
    source=hex64,
    revision=text("(git:[0-9a-f]{40}(?:[0-9a-f]{24})?|sha256:[0-9a-f]{64})"),
    buildkit=text(r"[a-zA-Z0-9 +._/@:-]+"),
    python=text(r"[0-9.]+"),
    features=vector(text("[a-z0-9-]+"), 32),
)
release["$schema"] = schema["$schema"]
if __name__ == "__main__":
    (Path(__file__).resolve().parents[1] / "schema/release-v1.json").write_text(
        json.dumps(release, indent=2) + "\n"
    )
