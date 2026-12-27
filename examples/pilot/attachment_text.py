"""Extract a bounded text page from an explicitly selected attachment."""

import codecs
import re
import signal
import subprocess
import tempfile

MAX_INPUT = 10 * 1024 * 1024
MAX_OUTPUT = 1024 * 1024
PAGE = 12_000
TEXT_TYPES = {
    "text/plain",
    "text/csv",
    "text/tab-separated-values",
    "text/markdown",
    "text/calendar",
    "application/json",
}
CHARSETS = {
    "utf-8": "utf-8-sig",
    "utf8": "utf-8-sig",
    "us-ascii": "ascii",
    "ascii": "ascii",
    "iso-8859-1": "latin-1",
    "windows-1252": "cp1252",
}


def _pdf(data):
    # This runs in a threaded server. Apply limits in the child without
    # preexec_fn. A regular file, unlike a pipe, is subject to RLIMIT_FSIZE.
    # Read one extra byte to distinguish an exact fit from truncated output.
    with tempfile.TemporaryFile() as output:
        result = subprocess.run(
            [
                "/usr/bin/prlimit",
                "--cpu=3",
                "--as=268435456",
                "--core=0",
                "--nofile=64",
                f"--fsize={MAX_OUTPUT + 1}",
                "--",
                "/usr/bin/pdftotext",
                "-layout",
                "-enc",
                "UTF-8",
                "-",
                "-",
            ],
            input=data,
            stdout=output,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env={"LC_ALL": "C.UTF-8", "HOME": "/nonexistent"},
            timeout=5,
        )
        output.seek(0)
        raw = output.read(MAX_OUTPUT + 1)
        if result.returncode and not (
            result.returncode == -signal.SIGXFSZ and len(raw) > MAX_OUTPUT
        ):
            raise ValueError
        return raw


def extract(data: bytes, content_type: str, offset: int) -> dict:
    """Offsets count Unicode characters after decoding and control filtering."""
    if type(offset) is not int or not 0 <= offset < MAX_OUTPUT:
        return {"problem": "Invalid attachment text offset."}
    if len(data) > MAX_INPUT:
        return {"problem": "Attachment exceeds the 10 MiB text inspection limit."}
    mime, _, parameters = content_type.lower().partition(";")
    mime = mime.strip()
    if mime == "application/pdf":
        if not data.startswith(b"%PDF-"):
            return {"problem": "Invalid PDF attachment."}
        try:
            data = _pdf(data)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return {
                "problem": "Cannot read this PDF. It may be encrypted, damaged or too complex."
            }
        encoding = "utf-8"
    elif mime in TEXT_TYPES:
        # Never pass an arbitrary MIME parameter to the Python codec registry.
        charset = re.search(r'(?:^|;)\s*charset\s*=\s*"?([^";\s]+)', parameters)
        encoding = CHARSETS.get(charset[1] if charset else "utf-8")
        if not encoding:
            return {"problem": "Unsupported attachment text encoding."}
        if b"\0" in data:
            return {"problem": "This attachment appears to contain binary data."}
    else:
        return {
            "problem": "Text inspection supports PDF and simple text attachments only."
        }

    truncated = len(data) > MAX_OUTPUT
    # A byte limit can split a UTF-8 character. Drop only the incomplete tail.
    try:
        text = codecs.getincrementaldecoder(encoding)().decode(
            data[:MAX_OUTPUT], final=not truncated
        )
    except UnicodeError:
        return {"problem": "Cannot decode this attachment as text."}
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\f", "\n")
    text = "".join(c for c in text if c in "\t\n" or c.isprintable())
    if not text.strip():
        if mime == "application/pdf":
            return {"problem": "No text found in this PDF. Scans may require OCR."}
        return {"problem": "No readable text in this attachment."}
    if offset >= len(text):
        return {"problem": "Attachment text offset is past the available text."}
    end = offset + PAGE
    return {
        "text": text[offset:end],
        "next_offset": end if end < len(text) else None,
        "truncated": truncated,
    }
