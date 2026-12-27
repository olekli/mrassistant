"""Derive a single reply envelope from the fingerprint-verified original."""

import email.policy
import re
from email.errors import MultipartInvariantViolationDefect, ObsoleteHeaderDefect
from email.parser import HeaderParser

from mailbox_source import line, model_text
from reading import URL, reading

LOCAL = re.compile(r"[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+")
LABEL = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")
MAX_IDENTITIES = 100
STYLE_FIELDS = ("salutation", "formality", "closing", "signature")
FORWARD = re.compile(
    r"(?im)^[ \t_-]*(?:Forwarded message|Begin forwarded message|"
    r"Weitergeleitete Nachricht|Anfang der weitergeleiteten Nachricht)"
)


def valid_id(value):
    local, _, domain = value.partition("@")
    return (
        len(value) <= 254
        and LOCAL.fullmatch(local)
        and not local.startswith(".")
        and not local.endswith(".")
        and ".." not in local
        and all(LABEL.fullmatch(label) for label in domain.split("."))
    )


def addresses(headers, field, single=False):
    values = headers.get_all(field, [])
    if not values and not single:
        return []
    if len(values) != 1:
        raise ValueError("Missing or repeated address header")
    value = values[0]
    # A period in a display name (e.g. Dr. Smith) is safe to ignore.
    if (
        any(
            not isinstance(d, ObsoleteHeaderDefect) or str(d) != "period in 'phrase'"
            for d in value.defects
        )
        or not str(value).isprintable()
        or (
            single
            and (len(value.groups) != 1 or value.groups[0].display_name is not None)
        )
        or (single and len(value.addresses) != 1)
    ):
        raise ValueError("Ambiguous address")
    # HeaderRegistry accepts some obsolete syntax and repairs encoded and
    # quoted local parts. Require the exact addr-spec to occur unmodified.
    raw = next(v.strip() for k, v in headers.raw_items() if k.lower() == field.lower())
    result = []
    for address in value.addresses[:MAX_IDENTITIES]:
        if (
            not valid_id(address.addr_spec)
            or address.username.startswith("-")
            or len(address.username) > 64
            or address.addr_spec not in raw
            or (
                single
                and not (
                    raw == address.addr_spec or raw.endswith(f"<{address.addr_spec}>")
                )
            )
        ):
            raise ValueError("Unsupported address")
        result.append(address.username + "@" + address.domain.lower())
    return result


def identity_hints(headers):
    # A truncated To or Cc could hide a second matching sending account.
    # Keep display-name lookups bounded independently of sender selection.
    recipients = []
    for field in ("To", "Cc"):
        if field in headers and len(headers[field].addresses) > MAX_IDENTITIES:
            return []
        recipients.extend(addresses(headers, field))
    unique = list(dict.fromkeys(recipients))
    return unique if len(unique) <= MAX_IDENTITIES else []


def threading_ids(headers):
    def ids(name):
        values = [v for k, v in headers.raw_items() if k.lower() == name]
        if len(values) != 1:
            return []
        tokens = values[0].split()
        if not all(
            t.startswith("<") and t.endswith(">") and valid_id(t[1:-1]) for t in tokens
        ):
            return []
        return [t[1:-1] for t in tokens]

    original = ids("message-id")
    parent = original[0] if len(original) == 1 else None
    references = ids("references")
    if not references:
        previous = ids("in-reply-to")
        if len(previous) == 1:
            references = previous
    references = [r for r in dict.fromkeys(references) if r != parent]
    if parent:
        references.append(parent)
    return parent, references[-20:]


def _headers(raw):
    boundary = re.search(rb"\r?\n\r?\n", raw[:262144])
    if not boundary:
        raise ValueError("Missing headers")
    # Accept both encoded words and UTF-8 display names. An addr-spec must
    # still be plain ASCII.
    headers = HeaderParser(policy=email.policy.default).parsestr(
        raw[: boundary.end()].decode("utf-8", "surrogateescape")
    )
    # HeaderParser has no body to match a multipart Content-Type.
    if (
        any(
            not isinstance(d, MultipartInvariantViolationDefect)
            for d in headers.defects
        )
        or len(headers.get_all("Subject", [])) > 1
    ):
        raise ValueError("Malformed message")
    # A broken Reply-To must never silently direct mail to a different address.
    field = "Reply-To" if "Reply-To" in headers else "From"
    (to,) = addresses(headers, field, single=True)
    try:
        identities = identity_hints(headers)
        original_to = line(headers.get("To"))
    except Exception:  # noqa: BLE001 - malformed optional sender hints are discarded
        identities = []
        original_to = ""
    parent, references = threading_ids(headers)
    subject = str(headers.get("Subject", "")).replace("\t", " ").strip(" ")
    subject = subject.replace("\u00a0", " ").replace("\u202f", " ")
    if not subject.lower().startswith("re:"):
        subject = ("Re: " + subject).rstrip(" ")
    if len(subject) > 2000 or not subject.isprintable():
        raise ValueError("Unsupported reply subject")
    mail = {k: line(headers.get(k)) for k in ("from", "date", "subject")}
    mail["to"] = original_to
    envelope = {
        "to": to,
        "subject": subject,
        "parent": parent,
        "references": references,
        "identities": identities,
    }
    name = line(headers[field].addresses[0].display_name, 120)
    return envelope, mail, name if "@" not in name else ""


def reply_envelope(raw):
    """Derive a session reply's destination without reading or generating text."""
    envelope, _, name = _headers(raw)
    return dict(envelope, recipient_name=name)


def style_evidence(context):
    """Keep local routing fields and correspondence identifiers out of model input."""

    def fields(entry):
        return {
            key: entry[key] for key in STYLE_FIELDS if isinstance(entry.get(key), str)
        }

    confirmed = context.get("confirmed_style")
    notes = context.get("recipient_notes")
    if notes is not None and (
        not isinstance(notes, str) or len(notes.encode("utf-8")) > 8000
    ):
        raise ValueError("Invalid recipient notes")
    return {
        "recipient_name": context.get("recipient_name", ""),
        **({"recipient_notes": notes} if notes else {}),
        "confirmed_style": fields(confirmed) if confirmed is not None else None,
        "suggestion": fields(context.get("suggestion") or {}),
        "conflicts": [k for k in context.get("conflicts", []) if k in STYLE_FIELDS],
        "examples": [
            dict(fields(entry), source=entry["source"], index=entry["index"])
            for entry in context.get("examples", [])[:5]
            if entry["source"] in ("sent", "quoted", "received")
            and type(entry["index"]) is int
        ],
    }


def prepare(raw, note, *, reply_context=...):
    if not note.strip():
        raise ValueError("Missing instruction")
    envelope, mail, name = _headers(raw)
    record = {"note": note, "mail": mail}
    # Older jobs omit the key. An explicit null means verification failed.
    if reply_context is not ...:
        if (
            not isinstance(reply_context, dict)
            or reply_context.get("recipient") != envelope["to"]
            or reply_context.get("subject") != envelope["subject"]
        ):
            raise ValueError("Reply context does not match the source")
        record["reply_context"] = style_evidence(
            dict(reply_context, recipient_name=name)
        )

    text = URL.sub("[link]", reading(raw))
    # An explicit forward may carry the entire question below the quote boundary.
    # Keep it separate from the direct exchange and within the usual input budget.
    marker = FORWARD.search(text)
    if not marker and re.match(r"(?i)^(?:Fwd?|WG|Weiterleitung):", mail["subject"]):
        marker = re.search(
            r"(?im)^[ \t_-]*(?:Original Message|Originalnachricht|"
            r"Ursprüngliche Nachricht|From:|Von:|>)",
            text,
        )
    mail["body"] = model_text(text[: marker.start()] if marker else text)
    if marker and len(mail["body"]) < 9000:
        size = min(4000, 9000 - len(mail["body"]))
        excerpt = text[marker.start() : marker.start() + size]
        mail["forwarded"] = re.sub(r"[^\s<>]{1,64}@[^\s<>]+", "[address]", excerpt)[
            :size
        ]
    return envelope, record


def body(result):
    if set(result) != {"index", "body"} or not isinstance(result["body"], str):
        raise ValueError("Unexpected draft content")
    text = result["body"].replace("\r\n", "\n").strip("\n")
    text = text.replace("\u00a0", " ").replace("\u202f", " ")
    if (
        not text.strip()
        or len(text.encode()) > 32768
        or any(c not in "\n\t" and not c.isprintable() for c in text)
    ):
        raise ValueError("Invalid draft body")
    return text
