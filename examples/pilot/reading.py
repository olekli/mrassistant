"""Read-only MIME alternatives for people. Never fetch resources or run sender markup."""

import email.policy
import re
from email.parser import BytesParser
from html import escape
from html.parser import HTMLParser
from urllib.parse import urlsplit

LIMIT = 240000
BLOCK = {
    "p",
    "div",
    "address",
    "section",
    "article",
    "header",
    "footer",
    "blockquote",
    "pre",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "ul",
    "ol",
    "li",
    "table",
    "tr",
}
TAGS = BLOCK | {
    "a",
    "b",
    "strong",
    "i",
    "em",
    "code",
    "u",
    "s",
    "small",
    "sup",
    "sub",
    "th",
    "td",
    "tbody",
    "thead",
    "tfoot",
    "br",
    "hr",
}
SKIP = {"head", "style", "script", "template", "svg", "math", "iframe", "object"}
URL = re.compile(r"""https?://[^\s<>"']+""", re.IGNORECASE)
PLACEHOLDER = re.compile(
    r"html[- ](?:capable|enabled|compatible|fäh\w*)"
    r"|(?:view|read|display|open|requires?|support|anzeigen|lesen).{0,80}\bhtml\b"
    r"|\bhtml[- ](?:only|format|version|message|mail|e-mail)\b"
    r"|\b(?:nur|ausschließlich)\s+(?:als|in|im)\s+html\s+"
    r"(?:möglich|darstellbar|lesbar|angezeigt|dargestellt|gelesen)\b",
    re.IGNORECASE | re.DOTALL,
)


def clean(text):
    return "".join(c for c in text if c in "\n\t" or c.isprintable())


def bounded(text):
    data = text.encode()
    if len(data) <= LIMIT:
        return text
    return data[:LIMIT].decode(errors="ignore") + "\n[Long body truncated]"


def safe_url(value):
    if not value or len(value) > 4096 or not URL.fullmatch(value) or "\\" in value:
        return False
    try:
        parts = urlsplit(value)
        return bool(
            parts.hostname
            and parts.username is None
            and parts.port != 0
            and clean(value) == value
        )
    except ValueError:
        return False


class TerminalText:
    """Lay out the reader's visible text without inserting destination URLs."""

    def __init__(self):
        self.lines = []
        self.pending = []
        self.gap = False
        self.pre = False
        self.anchor = None
        self.link_table = False
        self.spanning_cell = False
        self.spanning_line = None

    def flush(self, gap=False):
        data = "".join(self.pending)
        self.pending.clear()
        single_span = False
        if self.pre:
            text = data.strip("\n").expandtabs(4)
        else:
            # Outside <pre>, only table cell boundaries can insert tabs.
            # Layout tables often consist entirely of empty spacer cells.
            cells = [" ".join(s.split()) for s in data.split("\t") if s.strip()]
            text = " | ".join(cells)
            single_span = self.spanning_cell and len(cells) == 1
        if text:
            if self.gap and self.lines:
                self.lines.append("")
            self.gap = False
            if single_span:
                self.spanning_line = len(self.lines)
            self.lines.append(text)
        self.gap |= gap

    def start(self, tag, attrs):
        if tag in ("td", "th"):
            self.pending.append("\t")
            span = attrs.get("colspan") or ""
            self.spanning_cell = bool(re.fullmatch(r"[2-9]|[1-9][0-9]", span))
        elif tag in BLOCK or tag in ("br", "hr"):
            # A block may begin immediately after the opening anchor.
            # Do not count the preceding paragraph as part of the link.
            before_label = False
            if self.anchor:
                url, number, start, offset = self.anchor
                before_label = (
                    start == len(self.lines)
                    and not "".join(self.pending[offset:]).strip()
                )
            self.flush(tag in ("p", "pre", "hr", "table") or tag.startswith("h"))
            if before_label:
                self.anchor = (url, number, len(self.lines), 0)
            if tag == "table" and self.anchor:
                self.link_table = True
            if tag in ("tr", "table"):
                self.spanning_cell = False
            elif tag == "pre":
                self.pre = True
            elif tag == "hr":
                self.lines.append("────────")
                self.gap = True

    def end(self, tag, inside_table):
        if tag == "div" and inside_table:
            self.pending.append(" ")
        elif tag in BLOCK:
            self.flush(tag in ("p", "pre", "table") or tag.startswith("h"))
        if tag in ("tr", "table"):
            self.spanning_cell = False
        elif tag == "pre":
            self.pre = False

    def start_link(self, url, number):
        self.anchor = (url, number, len(self.lines), len(self.pending))
        self.link_table = False
        self.spanning_line = None

    def end_link(self):
        url, number, start, offset = self.anchor
        self.anchor = None
        reference = f"[{number}]"
        if len(self.lines) > start:
            # One linked card may include both a desktop price column
            # and the very same price in a full-width mobile row.
            if (
                self.link_table
                and self.spanning_line == len(self.lines) - 1
                and len(self.lines) >= start + 2
                and self.lines[-2].endswith(" | " + self.lines[-1])
            ):
                self.lines.pop()
            for i in range(start, len(self.lines)):
                if self.lines[i]:
                    title = self.lines[i]
                    self.lines[i] += " " + reference
                    # The link picker needs the card title just once.
                    return title if self.link_table else None
        else:
            label = "".join(self.pending[offset:]).strip()
            if not label or (label == url and len(url) > 48):
                del self.pending[offset:]
                self.pending.append(urlsplit(url).hostname)
            self.pending.append(" " + reference)

    def text(self):
        self.flush()
        return "\n".join(self.lines)


class Reader(HTMLParser):
    """Emit only known literal tags, escaped text and validated HTTP(S) anchors."""

    def __init__(self, preview=False):
        super().__init__()
        self.preview = TerminalText() if preview else None
        self.numbers = {}
        self.hidden = []
        self.markup = []
        self.text = []
        self.links = {}
        self.anchor = None
        self.lists = []
        self.cells = []
        self.pre = False

    def link(self, url, label=""):
        if safe_url(url) and (len(self.links) < 500 or url in self.links):
            if url not in self.links:
                self.numbers[url] = len(self.links) + 1
            if url not in self.links or not self.links[url]:
                self.links[url] = " ".join(label.split())[:180]
            return True
        return False

    def scan_links(self, text):
        for match in URL.finditer(text):
            value = match.group().rstrip(".,;:!?")
            for left, right in [("(", ")"), ("[", "]")]:
                if value.endswith(right) and value.count(right) > value.count(left):
                    value = value[:-1]
            self.link(value)

    def handle_starttag(self, tag, attrs):
        if tag == "body" and self.hidden == ["head"]:
            self.hidden.clear()
        if tag in SKIP:
            self.hidden.append(tag)
        if self.hidden:
            return
        attrs = dict(attrs)
        if tag == "img":
            if attrs.get("alt"):
                self.handle_data(" " + attrs["alt"] + " ")
            return
        if tag not in TAGS:
            return
        if tag == "a":
            href = attrs.get("href")
            if not self.link(href):
                return
            if self.preview:
                self.preview.start_link(href, self.numbers[href])
            self.anchor = href, len(self.text)
            self.markup.append(
                f'<a href="{escape(href)}" rel="noreferrer noopener" target="_blank">'
            )
            return
        if self.preview:
            self.preview.start(tag, attrs)
        extra = ""
        if tag in ("td", "th"):
            for name in ("colspan", "rowspan"):
                val = attrs.get(name) or ""
                if re.fullmatch("[1-9][0-9]?", val):
                    extra += f' {name}="{val}"'
            if self.cells and self.cells[-1]:
                self.text.append(" | ")
            if self.cells:
                self.cells[-1] = True
        self.markup.append(f"<{tag}{extra}>")
        if tag == "table":
            self.cells.append(False)
        elif tag == "tr" and self.cells:
            self.cells[-1] = False
        elif tag in ("ul", "ol"):
            self.lists.append(1 if tag == "ol" else 0)
        if tag in BLOCK or tag in ("br", "hr"):
            self.text.append(" " if self.cells and tag in ("p", "div") else "\n")
        if tag == "li":
            if self.lists and self.lists[-1]:
                self.emit(f"{self.lists[-1]}. ")
                self.lists[-1] += 1
            else:
                self.emit("• ")
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self.emit("#" * int(tag[1]) + " ")
        elif tag == "hr":
            self.text.append("────────")
        elif tag == "pre":
            self.pre = True

    def emit(self, value):
        self.text.append(value)
        if self.preview:
            self.preview.pending.append(value)

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag not in TAGS or tag in ("br", "hr"):
            return
        if tag == "a" and not self.anchor:
            return
        if tag == "a" and self.anchor:
            url, pos = self.anchor
            label = "".join(self.text[pos:]).strip()
            title = self.preview.end_link() if self.preview else None
            self.link(url, title or label)
            if label != url:
                self.text.append(f" <{url}> ")
            if not label:
                self.markup.append(escape(url))
            self.anchor = None
        if tag == "table" and self.cells:
            self.cells.pop()
        if tag in ("ul", "ol") and self.lists:
            self.lists.pop()
        if tag == "pre":
            self.pre = False
        if tag in BLOCK:
            self.text.append(" " if self.cells and tag in ("p", "div") else "\n")
        if self.preview:
            self.preview.end(tag, bool(self.cells))
        self.markup.append(f"</{tag}>")

    def handle_data(self, data):
        if not self.hidden:
            data = clean(data.replace("\xa0", " "))
            if not self.anchor:
                self.scan_links(data)
            self.markup.append(escape(data))
            self.emit(data if self.pre else re.sub(r"\s+", " ", data))


def content(msg, kind):
    part = msg.get_body(preferencelist=(kind,))
    if part is None:
        return ""
    try:
        return part.get_content(errors="replace")
    except (LookupError, UnicodeError):
        return (part.get_payload(decode=True) or b"").decode("utf-8", "replace")


def reading(raw, details=False, *, preview=False):
    msg = BytesParser(policy=email.policy.default).parsebytes(raw)
    plain = bounded(clean(content(msg, "plain"))).strip("\n")
    if not plain.strip():
        plain = ""
    placeholder = len(plain) < 500 and PLACEHOLDER.search(plain)
    if plain and not placeholder and not details:
        return plain
    html = content(msg, "html")
    reader = Reader(preview)
    if html:
        try:
            reader.feed(html[:1000000])
            reader.close()
        except (ValueError, AssertionError, RecursionError):
            reader = Reader(preview)
        if len(html) > 1000000:
            reader.handle_data("\n[Long body truncated]")
    if reader.preview:
        rendered = bounded(reader.preview.text())
    else:
        lines = "".join(reader.text).splitlines()
        rendered = bounded("\n".join(s.strip() for s in lines if s.strip()))
    use_html = bool(rendered and (not plain or placeholder))
    if not details:
        return (rendered if use_html else plain) or "[No text body]"
    reader.scan_links(plain)
    markup = "".join(reader.markup)
    if not rendered or len(markup.encode()) > 2000000:
        markup = "<pre>" + escape(rendered or plain or "[No text body]") + "</pre>"
    return {
        "plain": plain,
        "rendered": rendered,
        "use_html": use_html,
        "markup": markup,
        "links": list(reader.links.items()),
    }
