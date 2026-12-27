"""Git checkpoint format. The trusted worker always enforces the same checks."""

from __future__ import annotations

import base64
import re
import unicodedata
from pathlib import PurePosixPath

from .common import digest, fields, require

MAX_FILE = 256 * 1024
MAX_SNAPSHOT = 4 * 1024 * 1024
MAX_DIFF = 256 * 1024
SUFFIXES = frozenset(
    "md txt rst tex bib org py sh rs js ts go html css sql yaml yml toml json csv tsv".split()
)
EXCLUDE = frozenset(
    "tmp scratch uploads input attachments downloads output messages mails mail maildir "
    "email history sessions cache dist target build node_modules venv __pycache__ "
    "credentials private secrets tokens auth login .git".split()
)
SECRET = re.compile(
    r"(?i)(?:-----BEGIN [\w ]*PRIVATE KEY|"
    r"\b(?:authorization|passwd|password|access_token|refresh_token|id_token|client_secret|api[_-]?key)"
    r"""["']?\s*[:=]\s*["']?[^\s"']{6,}|"""
    r"\b(?:ghp_|github_pat_|sk-[a-zA-Z0-9_-]*|xox[baprs]-)[\w-]{16,}|"
    r"\beyJ[\w-]{12,}\.[\w-]{12,}\.[\w-]{8,}|https?://\S+:[^/\s@]+@)"
)


def allowed(path):
    if not isinstance(path, str) or len(path.encode()) > 480 or not path:
        return False
    item = PurePosixPath(path)
    if (
        str(item) != path
        or item.is_absolute()
        or len(item.parts) > 10
        or path != unicodedata.normalize("NFC", path)
    ):
        return False
    for part in item.parts:
        if (
            len(part.encode()) > 150
            or not re.fullmatch(r"[\w][\w .()-]*", part)
            or part.endswith((" ", "."))
            or part.casefold() in EXCLUDE
            or part.casefold().split(".")[0] in EXCLUDE
        ):
            return False
    return (
        item.suffix[1:].casefold() in SUFFIXES or item.name == "Makefile"
    ) and not SECRET.search(path)


def safe(path, raw):
    require(allowed(path) and len(raw) <= MAX_FILE and b"\0" not in raw)
    text = raw.decode("utf-8")
    require(
        not SECRET.search(text)
        and all(ch in "\r\n\t" or unicodedata.category(ch) not in ("Cc", "Cf") for ch in text)
    )


def blob(raw):
    return {"size": len(raw), "sha256": digest(raw), "data": base64.b64encode(raw).decode()}


def unpack(item, limit):
    require(
        type(item["size"]) is int
        and 0 <= item["size"] <= limit
        and isinstance(item["data"], str)
        and len(item["data"]) <= 4 * ((limit + 2) // 3)
    )
    raw = base64.b64decode(item["data"], validate=True)
    require(len(raw) == item["size"] and item["sha256"] == digest(raw))
    return raw


def validate(snapshot):
    fields(snapshot, ("summary", "files", "deleted", "base"))
    title = snapshot["summary"]
    require(
        type(title) is str
        and 0 < len(title) <= 160
        and title.isprintable()
        and not SECRET.search(title)
    )
    require(snapshot["base"] is None or re.fullmatch("[0-9a-f]{40}", snapshot["base"]))
    files, deleted = snapshot["files"], snapshot["deleted"]
    require(type(files) is list and type(deleted) is list and 0 < len(files) + len(deleted) <= 256)
    paths = set()
    total = 0
    content = {}
    for entry in files:
        fields(entry, ("path", "data", "size", "sha256"))
        path = entry["path"]
        raw = unpack(entry, MAX_FILE)
        safe(path, raw)
        total += len(raw)
        require(total <= MAX_SNAPSHOT and path.casefold() not in paths)
        paths.add(path.casefold())
        content[path] = raw
    for path in deleted:
        require(allowed(path) and path.casefold() not in paths)
        paths.add(path.casefold())
    return content
