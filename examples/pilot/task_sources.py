"""Resolve the state service's task sources before constructing a model request."""

from mailbox_source import line
from reading import URL, Reader, reading

LIMIT = 9000
TRUNCATED = "\n[Text truncated]\n"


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
    return text


def messages(mailbox, sources):
    """Keep local keys, fingerprints, revisions and routing data off the wire."""
    records = []
    for source in sources:
        if not isinstance(source, dict) or source.get("source") not in ("mail", "slack"):
            raise ValueError("Missing original correspondence")
        notes = source["notes"]
        if not isinstance(notes, list) or not all(type(n) is int and n >= 0 for n in notes):
            raise ValueError("Invalid note references")
        body = _slack(source["posts"]) if source["source"] == "slack" else _mail(mailbox, source)
        records.append(
            {
                "source": source["source"],
                "date": line(URL.sub("[link]", source["date"]), 128),
                "subject": line(URL.sub("[link]", source["subject"]), 512),
                "body": body,
                "notes": notes,
            }
        )
    return records
