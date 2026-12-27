"""List context uploads and read text or exact bytes from a selected revision."""

import base64
import codecs
import hashlib
import heapq
import os
import re
import stat
from contextlib import ExitStack

import attachment_text

DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
READ = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
STALE = "Upload unavailable or changed. List uploads again."
# Never pass a caller-supplied codec name to Python's codec registry.
ENCODINGS = {
    "utf-8": "utf-8-sig",
    "utf-16le": "utf-16-le",
    "utf-16be": "utf-16-be",
    "utf-32le": "utf-32-le",
    "utf-32be": "utf-32-be",
    "windows-1252": "cp1252",
    "windows-1250": "cp1250",
    "iso-8859-1": "latin-1",
    "iso-8859-15": "iso8859-15",
    "mac-roman": "mac-roman",
    "cp437": "cp437",
    "cp850": "cp850",
    "shift-jis": "shift_jis",
    "gb18030": "gb18030",
    "big5": "big5",
}
# The little-endian UTF-32 mark begins with the entire UTF-16 mark.
BOMS = (
    (codecs.BOM_UTF32_LE, "utf-32le"),
    (codecs.BOM_UTF32_BE, "utf-32be"),
    (codecs.BOM_UTF16_LE, "utf-16le"),
    (codecs.BOM_UTF16_BE, "utf-16be"),
)


def _revision(context, name, info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return None
    revision = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return hashlib.sha256(f"{context}\0{name}\0{revision}".encode()).hexdigest()


def _entries(folder, context):
    with os.scandir(folder) as entries:
        for entry in entries:
            name = entry.name
            if name.startswith(".") or "\\" in name or not name.isprintable():
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            token = _revision(context, name, info)
            if token:
                yield -info.st_mtime_ns, name, {
                    "filename": name,
                    "size": info.st_size,
                    "revision": token,
                }


def _text(data, name, offset, encoding):
    if data.startswith(b"%PDF-") or name.lower().endswith(".pdf"):
        return attachment_text.extract(data, "application/pdf", offset)
    if encoding is None:
        encoding = next((name for bom, name in BOMS if data.startswith(bom)), "utf-8")
    if encoding != "utf-8":
        # Convert only the bounded prefix needed by the shared text pager.
        # Its offsets count characters after control filtering, independent
        # of the original byte encoding. It also removes a leading BOM.
        decoder = codecs.getincrementaldecoder(ENCODINGS[encoding])()
        converted = bytearray()
        chunk = 16 * 1024
        try:
            for start in range(0, len(data), chunk):
                end = start + chunk
                part = decoder.decode(data[start:end], final=end >= len(data))
                converted.extend(part.encode("utf-8"))
                if len(converted) > attachment_text.MAX_OUTPUT:
                    break
        except UnicodeError:
            return {"problem": "Cannot decode this upload with the selected encoding."}
        data = bytes(converted)
    return attachment_text.extract(data, "text/plain", offset)


def _bytes(folder, context, item, offset, count):
    """Pin one revision, including the directory entry, across the read."""
    name = item["filename"]
    with os.fdopen(os.open(name, READ, dir_fd=folder), "rb") as source:
        fd = source.fileno()
        for info in (os.fstat(fd), os.stat(name, dir_fd=folder, follow_symlinks=False)):
            if _revision(context, name, info) != item["revision"]:
                raise OSError(STALE)
        data = os.pread(fd, count, offset)
        if len(data) != count:
            raise OSError(STALE)
        for info in (os.fstat(fd), os.stat(name, dir_fd=folder, follow_symlinks=False)):
            if _revision(context, name, info) != item["revision"]:
                raise OSError(STALE)
        return data


def _identify(folder, context, item, selected=None):
    """Hash only the displayed page or the selected entry, never the directory."""
    revision = item["revision"]
    token = revision
    data = None
    if item["size"] <= attachment_text.MAX_INPUT:
        # Size and timestamps alone can miss an in-place replacement in a
        # single filesystem clock tick. Bind the ID to the bytes too. Larger
        # files support only range reads and are ineligible for staging.
        data = _bytes(folder, context, item, 0, item["size"])
        h = hashlib.sha256(revision.encode())
        h.update(data)
        token = revision[:32] + h.hexdigest()[:32]
    if selected is not None and selected != token:
        raise OSError(STALE)
    return {"filename": item["filename"], "size": item["size"], "upload_id": token}, data


def _folder(stack, root, context):
    folder = None
    for component in (root, "contexts", context, "files", "uploads"):
        folder = os.open(component, DIRECTORY, dir_fd=folder)
        stack.callback(os.close, folder)
    return folder


def snapshot(root, request):
    """Private state-to-loader transfer. Never expose this as an MCP operation."""
    if set(request) != {"context", "upload_id"}:
        raise ValueError("Invalid snapshot request")
    context, token = request["context"], request["upload_id"]
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", context) or not re.fullmatch(r"[a-f0-9]{64}", token):
        raise ValueError("Invalid snapshot request")
    try:
        with ExitStack() as stack:
            folder = _folder(stack, root, context)
            for _, _, item in _entries(folder, context):
                if item["revision"][:32] == token[:32]:
                    public, data = _identify(folder, context, item, token)
                    if item["size"] > attachment_text.MAX_INPUT:
                        return {"problem": "oversized"}
                    return {**public, "sha256": hashlib.sha256(data).hexdigest(),
                            "data": base64.b64encode(data).decode("ascii")}
    except OSError:
        pass
    return {"problem": STALE}


def _read(folder, context, item, selected, offset, byte_count, encoding, code):
    name = item["filename"]
    size = item["size"]
    public, data = _identify(folder, context, item, selected)
    if byte_count is None:
        if size > attachment_text.MAX_INPUT:
            return {"problem": "Upload exceeds the 10 MiB text inspection limit."}
    else:
        if offset > size:
            return {"problem": "Upload byte offset is past the end of the file."}
        count = min(byte_count, size - offset)
        data = _bytes(folder, context, item, offset, count) if data is None else data[offset:offset + count]
    if code is not None:
        # The runner operates on one immutable snapshot without host file access.
        import upload_python

        page = upload_python.run(data, code)
    elif byte_count is None:
        page = _text(data, name, offset, encoding)
    else:
        end = offset + count
        page = {
            "offset": offset,
            "hex": data.hex(),
            "next_offset": end if end < size else None,
        }
    # A PDF conversion can take several seconds. Check the directory entry
    # again before returning any text or bytes, including on subsequent pages.
    after = os.stat(name, dir_fd=folder, follow_symlinks=False)
    if _revision(context, name, after) != item["revision"]:
        return {"problem": STALE}
    return {**public, **page}


def uploads(root, request):
    context = request["context"]
    offset = request["offset"]
    if not re.fullmatch(r"[a-z0-9_-]{1,64}", context) or type(offset) is not int:
        raise ValueError("Invalid upload request")
    if set(request) == {"context", "offset", "limit"}:
        limit = request["limit"]
        if type(limit) is not int or not 1 <= limit <= 30 or not 0 <= offset <= 100_000_000:
            raise ValueError("Invalid upload page")
        selected = None
    elif set(request) in (
        {"context", "offset", "upload_id"},
        {"context", "offset", "upload_id", "encoding"},
        {"context", "offset", "upload_id", "code"},
        {"context", "offset", "upload_id", "byte_count"},
    ):
        selected = request["upload_id"]
        if not re.fullmatch(r"[a-f0-9]{64}", selected):
            raise ValueError("Invalid upload selection")
        if "code" in request:
            code = request["code"]
            if offset or not isinstance(code, str) or not code.strip() or len(code.encode()) > 8000 or "\0" in code:
                raise ValueError("Invalid decoder request")
        elif "byte_count" in request:
            count = request["byte_count"]
            if type(count) is not int or not 1 <= count <= 4096 or not 0 <= offset < 2**53:
                raise ValueError("Invalid upload byte range")
        elif not 0 <= offset < attachment_text.MAX_OUTPUT or (
            "encoding" in request and request["encoding"] not in ENCODINGS
        ):
            raise ValueError("Invalid upload text selection")
    else:
        raise ValueError("Invalid upload request")

    with ExitStack() as stack:
        try:
            folder = _folder(stack, root, context)
        except FileNotFoundError:
            return {"problem": STALE} if selected else {"items": [], "next_offset": None}

        entries = _entries(folder, context)
        if selected:
            for _, _, item in entries:
                if item["revision"][:32] == selected[:32]:
                    try:
                        return _read(
                            folder, context, item, selected, offset,
                            request.get("byte_count"), request.get("encoding"), request.get("code"),
                        )
                    except OSError:
                        return {"problem": STALE}
            return {"problem": STALE}

        end = offset + limit
        rows = heapq.nsmallest(end + 1, entries)
        items = []
        for _, _, item in rows[offset:end]:
            try:
                items.append(_identify(folder, context, item)[0])
            except OSError:
                continue  # Disappeared or changed during the listing.
        return {
            "items": items,
            "next_offset": end if len(rows) > end else None,
        }
