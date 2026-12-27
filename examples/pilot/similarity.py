"""Prepare only the leased message and send one bounded text to the embedder."""

import contextlib
import email.policy
import http.client
import json
import re
import socket
import threading
from email.parser import BytesParser
from html.parser import HTMLParser

from mailbox_source import line, model_text
from reading import BLOCK, PLACEHOLDER, SKIP, clean, content
from usage_meter import deliver

MODEL = "mistral-embed"
PREPARATION = "mail-v1"
SERVICE = "mistral-embeddings-adapter.mistral-embeddings.svc"
MAX_REPLY = 64 * 1024
MAX_TEXT = 2048
FOOTER = re.compile(
    r"^(?:unsubscribe|manage (?:your )?(?:email )?preferences|"
    r"(?:newsletter )?(?:abmelden|abbestellen)|"
    r"sent from my |von meinem (?:iphone|ipad|smartphone) )\b",
    re.IGNORECASE,
)
URL = re.compile(r"<?(?:https?://|www\.)[^\s<>]+>?", re.IGNORECASE)


def adapter_address(value):
    """Allow the cluster service and a numeric loopback fixture only."""
    if value.rstrip("/") in (f"http://{SERVICE}:8080", "http://embedding-adapter.mrassistant-state.svc:8080"):
        return value.split("//", 1)[1].split(":", 1)[0], 8080
    match = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})/?", value)
    if match and 1 <= int(match[1]) <= 65535:
        return "127.0.0.1", int(match[1])
    raise ValueError("Expected the Mistral embeddings service or a loopback adapter")


class Body(HTMLParser):
    """Only visible text, without link targets, quoted blocks or sender markup."""

    def __init__(self):
        super().__init__()
        self.skip = []
        self.output = []

    def handle_starttag(self, tag, attrs):
        if self.skip:
            if self.skip[-1] == tag:
                self.skip.append(tag)
            return
        quoted = tag in ("div", "section") and any(
            name == "class"
            and re.search(
                r"\b(?:gmail_quote|gmail_signature|yahoo_quoted)\b", value or ""
            )
            for name, value in attrs
        )
        if quoted or tag in SKIP or tag in ("blockquote", "footer"):
            self.skip.append(tag)
        elif tag in BLOCK or tag in ("br", "hr", "td", "th"):
            self.output.append("\n")

    def handle_endtag(self, tag):
        if self.skip and self.skip[-1] == tag:
            self.skip.pop()
        if tag in BLOCK:
            self.output.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.output.append(data.replace("\xa0", " "))


def prepare(raw):
    """Stable mail-v1 text for examples and candidates. No other MIME parts."""
    msg = BytesParser(policy=email.policy.default).parsebytes(raw)
    subject = line(URL.sub("", str(msg.get("Subject", ""))), 256)
    body = clean(content(msg, "plain")[:32000]).strip()
    if not body or (len(body) < 500 and PLACEHOLDER.search(body)):
        parser = Body()
        parser.feed(content(msg, "html")[:256000])
        parser.close()
        body = clean("".join(parser.output))
    lines = []
    for row in model_text(body).splitlines():
        if FOOTER.match(row.strip()):
            break
        lines.append(row)
    body = line(URL.sub("", " ".join(lines)), MAX_TEXT)
    text = (subject + "\n" + body).strip()
    return text.encode()[:MAX_TEXT].decode("utf-8", "ignore").strip()


def embed(address, text):
    """Never use proxies, redirects, provider keys or automatic HTTP retries."""
    payload = json.dumps(
        {"model": MODEL, "texts": [text], "input_type": "document"},
        ensure_ascii=False,
    ).encode()
    with contextlib.closing(http.client.HTTPConnection(*address, timeout=5)) as conn:
        conn.connect()
        sock = conn.sock

        def cancel():
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

        timer = threading.Timer(40, cancel)
        timer.daemon = True
        timer.start()
        try:
            sock.settimeout(40)
            conn.request(
                "POST", "/embed", payload, {"Content-Type": "application/json"}
            )
            response = conn.getresponse()
            if response.status != 200:
                return None, None, "throttled" if response.status == 429 else "provider"
            body = response.read(MAX_REPLY + 1)
            if len(body) > MAX_REPLY or response.length not in (0, None):
                return None, None, "invalid"
        finally:
            timer.cancel()
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return None, None, "invalid"
    if not isinstance(data, dict) or data.get("model") != MODEL:
        return None, None, "invalid"
    tokens = data.get("total_tokens")
    if type(tokens) is not int or not 0 < tokens < 2**31:
        return None, None, "invalid"
    vectors = data.get("embeddings")
    if (
        not isinstance(vectors, list)
        or len(vectors) != 1
        or not isinstance(vectors[0], list)
        or len(vectors[0]) != 1024
        or not all(
            type(v) in (float, int) and abs(v) <= 3.402823466e38 for v in vectors[0]
        )
        or not any(abs(v) >= 2**-149 for v in vectors[0])
    ):
        return None, tokens, "invalid"
    return vectors[0], tokens, None


def process(mailbox, address, job):
    try:
        fingerprint = job["fingerprint"]
        if not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
            return None, None, "source"
        raw, _, _ = mailbox.read(job["key"], fingerprint, max_size=16 * 1024 * 1024)
        text = prepare(raw)
    except Exception:  # noqa: BLE001 - malformed MIME must not strand the lease
        return None, None, "source"
    if not text:
        return None, None, "empty"
    try:
        return embed(address, text)
    except (OSError, http.client.HTTPException):
        return None, None, "provider"


def step(call, mailbox, address, pause=None):
    """State leases one attempt and owns scheduling, visibility and accounting."""
    if pause and pause.exists():
        return False
    job = call("similarity_next", model=MODEL, preparation=PREPARATION)
    if job is None:
        return False
    vector, tokens, problem = process(mailbox, address, job)
    deliver(
        call,
        "similarity_finish",
        id=job["id"],
        vector=vector,
        total_tokens=tokens,
        problem=problem,
    )
    return 30 if problem in ("provider", "throttled", "invalid") else 1
