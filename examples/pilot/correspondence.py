"""Small, untrusted style examples. Never pass prior message bodies to the model."""

import email.policy
import re
from email.parser import BytesHeaderParser

from reading import reading
from replies import addresses

# Only complete lines matching a conventional greeting or sign-off can leave
# the adapter. In particular there are no "first/last N words" fallbacks.
GREETING = re.compile(
    r"(?:Sehr geehrte[rns]?|Liebe[rns]?|Guten (?:Morgen|Tag|Abend)|Hallo|Moin(?: Moin)?|"
    r"Hey|Hi|Hello|Dear|Good (?:morning|afternoon|evening))"
    r"(?:,? (.{1,80}?))?[,!:]?",
    re.IGNORECASE,
)
CLOSING = re.compile(
    r"(?:(?:Mit (?:freundlichen|besten|herzlichen|lieben) Gr(?:ü|ue)(?:ß|ss)en)|"
    r"(?:(?:Viele|Beste|Herzliche|Liebe|Schöne|Freundliche|Schönste|Kollegiale) )?"
    r"Gr(?:ü|ue)(?:ß|ss)e|Gru(?:ß|ss)|LG|VG|MfG|Best(?: wishes| regards)?|Kind regards|"
    r"Warm regards|Regards|Sincerely|Yours(?: sincerely| faithfully)?|Cheers|Thanks),?",
    re.IGNORECASE,
)
BOUNDARY = re.compile(
    r"^(?:>|(?:From|Von|Gesendet|Sent|Subject|Betreff):|[-_ ]*(?:Original|Ursprüngliche|"
    r"Forwarded|Weitergeleitete)|Begin forwarded message|Am .+ schrieb|On .+ wrote:)",
    re.IGNORECASE,
)
ATTRIBUTION = re.compile(r"(?:Am .+? schrieb (.+):|On .+? (.+) wrote:)", re.IGNORECASE)
HONORIFIC = re.compile(
    r"^(?:(?:Frau|Herrn?|Prof|Dr|Mr|Mrs|Ms|Miss)\.? )+", re.IGNORECASE
)
FIELDS = ("salutation", "formality", "closing", "signature")


def name(text):
    if text.count(",") == 1:  # Directory display name: "Family, Dr. Given".
        family, given = text.split(",")
        text = f"{given.strip()} {family.strip()}"
    return HONORIFIC.sub("", text.strip()).casefold()


def personal_name(text, known):
    """Match names rather than arbitrary lines of quoted correspondence."""
    if not text or len(text) > 80:
        return False
    value = HONORIFIC.sub("", text)
    words = value.split()
    if not (
        1 <= len(words) <= 5
        and all(
            w[0].isupper() and all(c.isalpha() or c in "-’'" for c in w) for w in words
        )
    ):
        return False
    return not known or value.casefold() in {known, *known.split()}


def style(lines, addressee="", author=""):
    opening = closing = signature = ""
    if lines:
        match = GREETING.fullmatch(lines[0])
        if match and (not match[1] or personal_name(match[1], addressee)):
            opening = lines[0]
    text = []
    for i, row in enumerate(lines):
        if row in ("--", "---"):
            break
        if CLOSING.fullmatch(row):
            closing = row
            if i + 1 < len(lines) and personal_name(lines[i + 1], author):
                signature = lines[i + 1]
            break
        text.append(row)
    if not closing and author and text and personal_name(text[-1], author):
        signature = text.pop()
    text = " ".join(text)
    informal = re.search(
        r"\b(du|dich|dir|dein(?:e|en|em|er|es)?)\b", text, re.IGNORECASE
    )
    formal = re.search(r"\b(Sie|Ihnen|Ihre[nrms]?)\b", text) or re.search(
        r"\b(Frau|Herrn?)\b|^Sehr geehrt", opening, re.IGNORECASE
    )
    formality = "" if bool(informal) == bool(formal) else "du" if informal else "Sie"
    return {
        "salutation": opening,
        "formality": formality,
        "closing": closing,
        "signature": signature,
    }


def sections(text):
    """Top-level text and at most one directly attributed, single-level quote."""
    rows = [" ".join(s.split()) for s in text[:16000].splitlines() if s.strip()]
    for i, row in enumerate(rows):
        if BOUNDARY.match(row):
            quote = []
            attribution = ATTRIBUTION.fullmatch(row) if len(row) <= 500 else None
            if attribution:
                for q in rows[i + 1 :]:
                    if not q.startswith(">"):
                        break
                    q = q[1:].strip()
                    if BOUNDARY.match(q):
                        break
                    if q:
                        quote.append(q)
            return rows[:i], attribution, quote
    return rows, None, []


def quoted_by_user(attribution, sender, user):
    if not attribution:
        return False
    german, english = attribution.groups()
    who = german or english
    if "@" in who:
        # Match a whole address, preserving case of the local part.
        address = re.search(r"(?:^|[< ])([^ <>@]+)@([^ <>@]+)>?$", who)
        return bool(
            address
            and who.count("@") == 1
            and f"{address[1]}@{address[2].lower()}" == sender
        )
    if len(user.split()) < 2:
        return False
    if german:
        return name(german) == user
    # English attribution may include a date before the author's name.
    return (
        name(re.sub(r"^.*(?:[0-9,]|[AP]M) ", "", english, flags=re.IGNORECASE)) == user
    )


def headers(raw):
    return BytesHeaderParser(policy=email.policy.default).parsebytes(raw[:262144])


def display(h, field, address):
    for addr, value in zip(addresses(h, field), h[field].addresses):
        if addr == address:
            return name(value.display_name)
    return ""


def incoming_examples(raw, sender, recipient, user, contact):
    h = headers(raw)
    if (
        addresses(h, "From", single=True) != [recipient]
        or h.get("Cc")
        or re.match(
            r"^(?:fw|fwd|wg|weiterleitung):", str(h.get("Subject", "")), re.IGNORECASE
        )
    ):
        return
    (to,) = addresses(h, "To", single=True)
    old_user, old_contact = display(h, "To", to), display(h, "From", recipient)
    if contact and old_contact and contact != old_contact:
        return  # Shared mailbox, different correspondent.
    # At another address the To name must not contradict the current user's
    # full name. Only directly attributed quotes are eligible in that case.
    if to != sender and (len(user.split()) < 2 or (old_user and user != old_user)):
        return
    direct, who, quote = sections(reading(raw))
    author = user or old_user
    other = contact or old_contact
    if to == sender:
        received = style(direct, author, other)
        if received["salutation"]:
            yield "received", received
    if quote and other and quoted_by_user(who, sender, author):
        outgoing = style(quote, other, author)
        if outgoing["salutation"] and (outgoing["signature"] or "@" in who[0]):
            yield "quoted", outgoing


def correspondence(mailbox, request):
    """The state service selects exact, visible sources, newest first."""
    sender, recipient = request["sender"], request["recipient"]
    incoming, sent = request["incoming"], request["sent"]
    if len(incoming) > 16 or len(sent) > 3:
        raise ValueError("Too many examples")

    def read(source, **options):
        key, fingerprint = source
        if not fingerprint:
            raise ValueError("Missing fingerprint")
        return mailbox.read(key, fingerprint, **options)[0]

    examples, conflicts = [], []
    user = contact = ""
    if sender:
        if request.get("source"):
            h = headers(read(request["source"]))
            field = "Reply-To" if "Reply-To" in h else "From"
            if addresses(h, field, single=True) != [recipient]:
                raise ValueError("Reply address changed")
            contact = display(h, field, recipient)
            if h.get("To"):
                user = display(h, "To", sender)
        for index, body in enumerate(sent):
            entry = style(sections(body)[0], contact, user)
            if any(entry.values()):
                examples.append(dict(source="sent", index=index, **entry))
        for index, source in enumerate(incoming):
            try:
                # A message with large attachments is not worth scanning for a greeting.
                raw = read(source, max_size=2 * 1024 * 1024)
                for kind, entry in incoming_examples(
                    raw, sender, recipient, user, contact
                ):
                    examples.append(dict(source=kind, index=index, **entry))
            except (
                OSError,
                KeyError,
                ValueError,
                UnicodeError,
                IndexError,
                TypeError,
                RecursionError,
            ):
                # Stale and malformed history is optional evidence.
                continue

    # A proposed draft may fill gaps at review time. It is never evidence.
    suggestion = style(sections(request.get("draft") or "")[0], contact, user)
    for field in FIELDS:
        values = {}
        for entry in examples:
            if entry["source"] == "received" and field != "formality":
                continue
            value = entry[field]
            if value:
                values.setdefault(value.rstrip(",!:").casefold(), value)
        if len(values) > 1:
            conflicts.append(field)
            suggestion[field] = ""
        elif values:
            suggestion[field] = next(iter(values.values()))

    examples.sort(key=lambda e: ("sent", "quoted", "received").index(e["source"]))
    return {"examples": examples[:5], "suggestion": suggestion, "conflicts": conflicts}
