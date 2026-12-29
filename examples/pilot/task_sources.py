"""Resolve the state service's task sources before constructing a model request."""

import re

import mail_attachments
from mailbox_source import line
from reading import URL, Reader, reading

LIMIT = 9000
TRUNCATED = "\n[Text truncated]\n"
MAX_DOCUMENTS = 2
DOCUMENT_LIMIT = 6000
DOCUMENT_TYPES = {
    "application/pdf",
    "text/plain",
    "text/csv",
    "text/markdown",
    "text/tab-separated-values",
}
DOCUMENT = re.compile(
    r"invoice|rechnung|receipt|quittung|beleg|offer|quotation|quote|angebot|"
    r"contract|vertrag|estimate|voranschlag|report|bericht|bescheid|protokoll"
)
ATTACHED = re.compile(
    r"\b(?:attach\w*|enclos\w*|pdfs?|anhang|anhänge|angehängt\w*|anliegend\w*|"
    r"anlagen?|anbei|beigefügt\w*|beiliegend\w*)\b"
)
FILE = re.compile(r"(?<![\w.-])[\w.-]{1,255}\.(?:pdf|txt|csv|md|docx?|xlsx?|jpe?g|png)\b")
SENSITIVE = re.compile(
    r"(?i)passw(?:or[dt]|örter)|credential|zugangsdaten|api[-_ ]?key|private[-_ ]?key|"
    r"(?:access|refresh)[-_ ]?token|authorization:|bearer\s|secret|"
    r"\b(?:IBAN|BIC|bankverbindung|kontonummer|account number|pin|token)\b|"
    r"\b[A-Z]{2}\d{2}(?:\s?\d){10,30}\b|[A-Za-z0-9_=-]{64,}"
)


def _documents(raw, hints):
    """Inspect only relevant files in the exact bytes used for this message."""
    hints = URL.sub("", hints).casefold()
    referenced = set(FILE.findall(hints))
    attached = bool(ATTACHED.search(hints) or referenced)
    if raw is None:
        return [{"status": "missing"}] if attached else []
    files = []
    for _, part, name in mail_attachments.parts(raw):
        name = name.replace("\\", "/").rsplit("/", 1)[-1].casefold()
        mime = part.get_content_type()
        if mime == "application/octet-stream" and name.endswith(".pdf"):
            mime = "application/pdf"
        if mime in DOCUMENT_TYPES and not SENSITIVE.search(name):
            files.append((part, name, mime))

    # Exact references win. Otherwise use a shared document label or number,
    # then a lone file for a generic reference. Do not send a bundle of
    # arbitrary files just because a message mentions an attachment.
    selected = []
    missing = set(referenced)
    numbers = set(re.findall(r"\d{4,}", hints))
    for item in files:
        name = item[1]
        if referenced:
            matches = {ref for ref in referenced if name == ref or name.endswith(" " + ref)}
            missing.difference_update(matches)
            if matches:
                selected.append(item)
        elif any(label in hints for label in DOCUMENT.findall(name)) or any(
            number in numbers for number in re.findall(r"\d{4,}", name)
        ):
            selected.append(item)
    if not selected and not referenced and (attached or DOCUMENT.search(hints)):
        if len(files) == 1 and (attached or not files[0][1] or DOCUMENT.search(files[0][1])):
            selected = files
        elif files:
            return [{"status": "ambiguous"}]

    documents = []
    for part, _, mime in selected[:MAX_DOCUMENTS]:
        data = mail_attachments.decode(part)
        page = mail_attachments.text(part, data, mime, 0)
        if "text" not in page:
            documents.append({"status": "unreadable"})
            continue
        text = URL.sub("[link]", page["text"])
        text = "\n".join(line for line in text.splitlines() if not SENSITIVE.search(line)).strip()
        if not text:
            documents.append({"status": "unreadable"})
            continue
        partial = page["truncated"] or page["next_offset"] is not None or len(text) > DOCUMENT_LIMIT
        documents.append(
            {"status": "truncated" if partial else "available", "text": text[:DOCUMENT_LIMIT]}
        )
    if missing or (attached and not documents):
        documents.append({"status": "missing"})
    elif len(selected) > MAX_DOCUMENTS or len(selected) > max(1, len(referenced)):
        documents.append({"status": "ambiguous"})
    return documents


def _slack(posts):
    if not posts:
        raise ValueError("Missing Slack thread")
    # Keep both the root question and recent replies on long threads. Strip
    # links before taking a tail excerpt so a URL suffix cannot survive.
    text = "\n".join(
        f"[{p['time']}] {'You' if p['own'] else p['author']}: {p['text']}" for p in posts
    )
    text = URL.sub("[link]", text)
    if len(text) <= LIMIT:
        return text
    tail = LIMIT - len(TRUNCATED) - LIMIT // 3
    return text[: LIMIT // 3] + TRUNCATED + text[-tail:]


def _mail(mailbox, source):
    raw = None
    if "key" in source:
        raw, _, _ = mailbox.read(source["key"], source["fingerprint"])
        # Use the same MIME and HTML fallback as the reader, including
        # forwards whose entire request may be below a quote boundary.
        text = reading(raw)
    elif source.get("markup"):
        # Additional IMAP stores sanitized markup and a display projection.
        # Re-read the former without the terminal's numbered link references.
        reader = Reader()
        reader.feed(source["markup"])
        reader.close()
        text = "".join(reader.text).strip() or source["body"]
    else:
        # Plain IMAP text is already decoded. Oversized HTML uses its bounded
        # display text instead of transferring an unbounded page of markup.
        text = source["body"]
    text = URL.sub("[link]", text)
    if len(text) > LIMIT:
        text = text[: LIMIT - len(TRUNCATED)] + TRUNCATED
    return text, raw


def messages(mailbox, sources, *, routing_notes=None):
    """Keep local keys, fingerprints, revisions and routing data off the wire."""
    records = []
    for source in sources:
        if not isinstance(source, dict) or source.get("source") not in ("mail", "slack"):
            raise ValueError("Missing original correspondence")
        notes = source["notes"]
        if not isinstance(notes, list) or not all(type(n) is int and n >= 0 for n in notes):
            raise ValueError("Invalid note references")
        if source["source"] == "slack":
            body, raw = _slack(source["posts"]), None
        else:
            body, raw = _mail(mailbox, source)
        record = {
            "source": source["source"],
            "date": line(URL.sub("[link]", source["date"]), 128),
            "subject": line(URL.sub("[link]", source["subject"]), 512),
            "body": body,
            "notes": notes,
        }
        if routing_notes is not None and source.get("inspect_attachments") is True:
            hints = "\n".join([record["subject"], body, *(routing_notes[n]["note"] for n in notes)])
            try:
                record["attachments"] = _documents(raw, hints)
            except Exception:  # noqa: BLE001 - malformed MIME must not hide the requested work
                record["attachments"] = [{"status": "unreadable"}]
        records.append(record)
    return records
