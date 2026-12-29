"""List or fetch a MIME attachment from a fingerprint-verified Maildir source."""

import base64
import hashlib
import re
from email.message import EmailMessage
from email.parser import BytesParser
from email.policy import default

MAX_MESSAGE = 32 * 1024 * 1024
MAX_ATTACHMENT = 10 * 1024 * 1024  # Base64 plus metadata must fit a 16 MiB frame.
MAX_PARTS = 256
MAX_ITEMS = 64
DIGEST = re.compile(r"[a-f0-9]{64}")


class AttachmentError(ValueError):
    """A fixed diagnostic safe to return through the adapter."""


def _parts(raw):
    # Limit the MIME tree during parsing, before it is materialized in memory.
    remaining = MAX_PARTS

    def factory(**kwargs):
        nonlocal remaining
        if not remaining:
            raise OverflowError
        remaining -= 1
        return EmailMessage(**kwargs)

    parser = BytesParser(policy=default.clone(message_factory=factory))
    for index, part in enumerate(parser.parsebytes(raw).walk(), 1):
        if part.is_multipart():
            continue
        name = part.get_filename() or ""
        if name or part.get_content_disposition() == "attachment":
            yield index, part, name


def parts(raw):
    """Bound the MIME tree before choosing any attachment for inspection."""
    if len(raw) > MAX_MESSAGE:
        raise AttachmentError("Original message exceeds 32 MiB.")
    try:
        items = list(_parts(raw))
    except (OverflowError, RecursionError):
        raise AttachmentError("Too many MIME parts or too deeply nested.") from None
    if len(items) > MAX_ITEMS:
        raise AttachmentError(f"Message has more than {MAX_ITEMS} attachments.")
    return items


def decode(part):
    # get_payload silently returns undecoded bytes for unknown encodings.
    encoding = part.get("Content-Transfer-Encoding", "7bit").lower()
    if encoding not in {"7bit", "8bit", "binary", "quoted-printable", "base64"}:
        raise AttachmentError("Unsupported attachment encoding.")
    data = part.get_payload(decode=True)
    if not isinstance(data, bytes) or part.defects:
        raise AttachmentError("Malformed attachment encoding.")
    return data


def text(part, data, mime, offset):
    from attachment_text import extract

    charset = part.get_content_charset()
    kind = f"{mime}; charset={charset}" if charset else mime
    return extract(data, kind, offset)


def _filename(name, index, mime):
    # Treat a MIME filename as a label. The session controls the destination.
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    label = re.sub(r"[^\w .()+-]", "_", base).strip(" .-")
    if not label or len(label.encode()) > 180:
        suffix = ".pdf" if mime == "application/pdf" else ".bin"
        return f"attachment-{index}{suffix}"
    return label


def attachments(mailbox, request):
    if not isinstance(request, dict) or set(request) - {"source", "attachment_id", "text_offset"}:
        raise ValueError("Invalid attachment request")
    source = request["source"]
    if not isinstance(source, list) or len(source) != 2:
        raise ValueError("Invalid source")
    key, fingerprint = source
    if not isinstance(key, str) or not key:
        raise ValueError("Missing source key")
    if not isinstance(fingerprint, str) or not DIGEST.fullmatch(fingerprint):
        raise ValueError("Missing source fingerprint")
    selected = request.get("attachment_id")
    if "text_offset" in request and not selected:
        raise ValueError("An attachment must be selected for inspection")
    if "attachment_id" in request and (
        not isinstance(selected, str) or not DIGEST.fullmatch(selected)
    ):
        return {"problem": "Unknown attachment. List attachments again."}

    try:
        raw = mailbox.read(key, fingerprint, max_size=MAX_MESSAGE)[0]
    except ValueError:
        return {"problem": "Original message changed, is unsafe or exceeds 32 MiB."}
    try:
        files = parts(raw)
    except AttachmentError as error:
        return {"problem": str(error)}

    items = []
    for index, part, name in files:
        token = hashlib.sha256(f"{fingerprint}:{index}".encode()).hexdigest()
        if selected and selected != token:
            continue
        mime = part.get_content_type()
        if not re.fullmatch(r"[a-z0-9!#$&^.+_-]{1,64}/[a-z0-9!#$&^.+_-]{1,127}", mime):
            mime = "application/octet-stream"
        try:
            data = decode(part)
        except AttachmentError as error:
            return {"problem": str(error)}
        item = {
            "attachment_id": token,
            "filename": _filename(name, index, mime),
            "content_type": mime,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "downloadable": len(data) <= MAX_ATTACHMENT,
        }
        if selected:
            if not item["downloadable"]:
                return {"problem": "Attachment exceeds the 10 MiB download limit."}
            if "text_offset" in request:
                return {**item, **text(part, data, mime, request["text_offset"])}
            return {**item, "data": base64.b64encode(data).decode("ascii")}
        items.append(item)
    if selected:
        return {"problem": "Unknown attachment. List attachments again."}
    return {"items": items}
