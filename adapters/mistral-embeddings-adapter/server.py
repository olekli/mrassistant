"""Stateless /embed adapter for Mistral. The caller owns batching and retries."""

import hashlib
import http.client
import json
import math
import os
from http import HTTPStatus
from threading import BoundedSemaphore

MODEL = "mistral-embed"
DIM = 1024
MAX_TEXTS = 128  # Maximum batch for compatible document clients
MAX_REQUEST = 4 * 1024 * 1024
MAX_RESPONSE = 8 * 1024 * 1024
STRICT_PATH = "/v1/embeddings/strict"
F32_MAX = 3.4028234663852886e38
F32_MIN_POSITIVE = 2**-149


class Failure(Exception):
    """Only static, public diagnostics may pass this boundary."""

    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.body = {"error_code": code, "error": message}


def too_large():
    return Failure(413, "batch_too_large", "Split the batch or shorten the input")


def unsupported_proof():
    return Failure(
        409, "strict_proof_unavailable", "Voyage proof unavailable for Mistral"
    )


def read_batch(environ, max_chars):
    length = environ.get("CONTENT_LENGTH", "")
    if not length or not length.isascii() or not length.isdecimal():
        raise Failure(400, "invalid_length", "Expected Content-Length")
    if len(length) > 10 or int(length) > MAX_REQUEST:
        raise too_large()
    raw = environ["wsgi.input"].read(int(length))
    try:
        if len(raw) != int(length):
            raise ValueError
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise Failure(400, "invalid_json", "Expected a JSON object") from None
    if not isinstance(data, dict):
        raise Failure(400, "invalid_json", "Expected a JSON object")
    if "strict_contract" in data or "truncation" in data:
        raise unsupported_proof()
    if data.get("model") != MODEL:
        raise Failure(400, "invalid_model", f"Expected model {MODEL}")
    if data.get("input_type") not in (None, "query", "document"):
        raise Failure(400, "invalid_input_type", "Expected query, document or null")
    texts = data.get("texts")
    if not isinstance(texts, list) or not texts:
        raise Failure(400, "invalid_texts", "Expected a non-empty array of strings")
    if len(texts) > MAX_TEXTS:
        raise too_large()
    for text in texts:
        if not isinstance(text, str) or not text.strip():
            raise Failure(400, "invalid_texts", "Expected non-blank text")
        try:
            text.encode("utf-8")
        except UnicodeError:
            raise Failure(400, "invalid_texts", "Expected Unicode text") from None
    if max_chars and sum(map(len, texts)) > max_chars:
        raise too_large()
    return texts


def normalize(payload, count):
    """Require a complete permutation and vectors usable by an f32 client."""
    invalid = Failure(502, "invalid_response", "Invalid Mistral embedding response")
    if not isinstance(payload, dict) or payload.get("model") != MODEL:
        raise invalid
    usage = payload.get("usage")
    tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
    if type(tokens) is not int or not 0 <= tokens <= 2**31 - 1:
        raise invalid
    rows = payload.get("data")
    if not isinstance(rows, list) or len(rows) != count:
        raise invalid
    vectors = [None] * count
    for row in rows:
        if not isinstance(row, dict):
            raise invalid
        index = row.get("index")
        if (
            type(index) is not int
            or not 0 <= index < count
            or vectors[index] is not None
        ):
            raise invalid
        vector = row.get("embedding")
        if not isinstance(vector, list) or len(vector) != DIM:
            raise invalid
        if not all(type(v) in (float, int) and abs(v) <= F32_MAX for v in vector):
            raise invalid
        if not any(abs(v) >= F32_MIN_POSITIVE for v in vector):
            raise invalid
        vectors[index] = vector
    return {"model": MODEL, "embeddings": vectors, "total_tokens": tokens}


def size_error(raw):
    """Recognize provider context errors without echoing any provider text."""
    try:
        error = json.loads(raw)
    except (ValueError, RecursionError):
        return False
    if not isinstance(error, dict):
        return False
    if error.get("code") in ("context_length_exceeded", "input_too_long"):
        return True
    message = error.get("message")
    if not isinstance(message, str):
        return False
    message = message.lower()
    return ("token" in message or "context length" in message) and any(
        word in message
        for word in ("exceed", "too many", "maximum", "too long", "at most")
    )


def embed(texts, api_key, timeout):
    # Mistral has no input_type. Keep query and document text unchanged.
    # In particular, never forward broker tags, caller headers or provider options.
    body = json.dumps(
        {"model": MODEL, "input": texts, "encoding_format": "float"}, ensure_ascii=False
    ).encode("utf-8")
    connection = http.client.HTTPSConnection("api.mistral.ai", timeout=timeout)
    try:
        connection.request(
            "POST",
            "/v1/embeddings",
            body,
            {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        )
        response = connection.getresponse()
        if response.status == 429:
            raise Failure(429, "rate_limit", "Mistral rate limit reached")
        if response.status == 413 or (
            response.status in (400, 422) and size_error(response.read(16384))
        ):
            raise too_large()
        if response.status != 200:
            raise Failure(502, "provider_error", "Mistral rejected the request")
        raw = response.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            raise Failure(502, "invalid_response", "Oversized Mistral response")
        return normalize(json.loads(raw), len(texts))
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise Failure(502, "provider_error", "Mistral request failed") from None
    finally:
        connection.close()


def mock_embed(texts):
    def vector(text):
        digest = hashlib.shake_256(text.encode("utf-8")).digest(DIM)
        values = [byte - 127.5 for byte in digest]
        norm = math.hypot(*values)
        return [v / norm for v in values]

    return {
        "model": MODEL,
        "embeddings": [vector(text) for text in texts],
        "total_tokens": sum(max(1, len(text) // 4) for text in texts),
    }


def create_app():
    mock = os.environ.get("MISTRAL_MOCK_MODE", "0")
    key = os.environ.get("MISTRAL_API_KEY", "").strip()
    if mock not in ("0", "1"):
        raise ValueError("MISTRAL_MOCK_MODE must be 0 or 1")
    if mock == "0" and (not key or not all("!" <= c <= "~" for c in key)):
        raise ValueError("Set MISTRAL_API_KEY for live requests")
    max_chars = int(os.environ.get("MISTRAL_MAX_BATCH_CHARS") or 0)
    timeout = int(os.environ.get("HTTP_TIMEOUT_SECONDS", "120"))
    if max_chars < 0 or timeout <= 0:
        raise ValueError("Invalid batch limit or timeout")
    # Keep one Gunicorn thread available for health checks during slow calls.
    slots = BoundedSemaphore(2)

    def dispatch(environ):
        path = environ["PATH_INFO"]
        method = environ["REQUEST_METHOD"]
        if (method, path) == ("GET", "/health"):
            return {"status": "ok"}
        if (method, path) == ("POST", STRICT_PATH):
            raise unsupported_proof()
        if (method, path) == ("POST", "/rerank"):
            raise Failure(501, "unsupported_operation", "Use the Voyage reranker")
        if (method, path) != ("POST", "/embed"):
            raise Failure(404, "not_found", "Unknown operation")
        texts = read_batch(environ, max_chars)
        if not slots.acquire(blocking=False):
            raise Failure(429, "busy", "Embedding capacity reached")
        try:
            return mock_embed(texts) if mock == "1" else embed(texts, key, timeout)
        finally:
            slots.release()

    def application(environ, start_response):
        try:
            result = dispatch(environ)
            status = 200
        except Failure as error:
            result, status = error.body, error.status
        body = json.dumps(result, allow_nan=False, separators=(",", ":")).encode()
        start_response(
            f"{status} {HTTPStatus(status).phrase}",
            [("Content-Type", "application/json"), ("Content-Length", str(len(body)))],
        )
        return [body]

    return application


if __name__ == "__main__":
    # Local rehearsal only. The container runs Gunicorn.
    from wsgiref.simple_server import WSGIRequestHandler, make_server

    class QuietHandler(WSGIRequestHandler):
        def log_message(self, *args):
            pass

    port = int(os.environ.get("PORT", "8080"))
    with make_server(
        "127.0.0.1", port, create_app(), handler_class=QuietHandler
    ) as server:
        server.serve_forever()
