"""Offline checks for the JSON contract and the Mistral HTTP boundary."""

import http.client
import io
import json
import math
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import server


def request(app, body=None, path="/embed", method="POST", length=None):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    env = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "CONTENT_LENGTH": str(len(raw)) if length is None else length,
        "wsgi.input": io.BytesIO(raw),
    }
    started = []
    data = b"".join(app(env, lambda status, headers: started.append(status)))
    (status,) = started
    return int(status[:3]), json.loads(data)


def app(**options):
    with patch.dict(os.environ, options, clear=True):
        return server.create_app()


def upstream():
    return {
        "model": "mistral-embed",
        "usage": {"prompt_tokens": 19, "total_tokens": 19},
        "data": [
            {"index": 1, "embedding": [0.25] * 1024},
            {"index": 0, "embedding": [-0.5] * 1024},
        ],
    }


class AdapterTest(unittest.TestCase):
    def setUp(self):
        # Even the live code path cannot make a network call.
        transport = patch.object(http.client, "HTTPSConnection", autospec=True)
        self.addCleanup(transport.stop)
        self.https = transport.start()
        self.connection = self.https.return_value
        self.response = self.connection.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = json.dumps(upstream()).encode()
        self.live = app(MISTRAL_API_KEY="fixture-secret", HTTP_TIMEOUT_SECONDS="42")
        self.batch = {"model": "mistral-embed", "texts": ["Rücksendung", "Order 3"]}

    def test_requires_explicit_mode_or_key(self):
        for config in (
            {},
            {"MISTRAL_API_KEY": " "},
            {"MISTRAL_MOCK_MODE": "true"},
            {"MISTRAL_MOCK_MODE": "1", "MISTRAL_MAX_BATCH_CHARS": "-1"},
        ):
            with self.subTest(config=config), self.assertRaises(ValueError):
                app(**config)

    def test_health_and_unsupported_operations(self):
        self.assertEqual(
            request(self.live, path="/health", method="GET"), (200, {"status": "ok"})
        )
        for path, code in (
            ("/v1/embeddings/strict", 409),
            ("/rerank", 501),
            ("/other", 404),
        ):
            status, body = request(self.live, self.batch, path)
            self.assertEqual(status, code)
            self.assertNotIn("no_truncation", body)
        self.https.assert_not_called()

    def test_validation_precedes_provider(self):
        cases = [
            (b"\xff", 400),
            (b"{", 400),
            ([], 400),
            ({}, 400),
            ({"texts": ["text"]}, 400),
            (dict(self.batch, model="voyage-4-large"), 400),
            (dict(self.batch, input_type="search"), 400),
            (dict(self.batch, texts="text"), 400),
            (dict(self.batch, texts=[]), 400),
            (dict(self.batch, texts=["valid", None]), 400),
            (dict(self.batch, texts=["\ud800"]), 400),
            (dict(self.batch, texts=["   "]), 400),
            (dict(self.batch, texts=["a"] * 129), 413),
            (dict(self.batch, strict_contract="voyage-no-truncation-v1"), 409),
            (dict(self.batch, truncation=False), 409),
        ]
        for body, code in cases:
            with self.subTest(body=body):
                self.assertEqual(request(self.live, body)[0], code)
        for length, expected in (
            ("", 400),
            ("-1", 400),
            ("bad", 400),
            ("999", 400),
            (str(server.MAX_REQUEST + 1), 413),
        ):
            self.assertEqual(request(self.live, self.batch, length=length)[0], expected)
        self.https.assert_not_called()

    def test_exact_wire_shape_and_order(self):
        for role in ("query", "document", None):
            with self.subTest(role=role):
                self.https.reset_mock()
                data = dict(
                    self.batch,
                    purpose="semantic_search",
                    username="local",
                    input_type=role,
                    metadata="private",
                    output_dimension=8,
                )
                status, result = request(self.live, data)
                self.assertEqual(status, 200)
                self.https.assert_called_once_with("api.mistral.ai", timeout=42)
                self.connection.request.assert_called_once()
                method, endpoint, raw, headers = self.connection.request.call_args.args
                self.assertEqual((method, endpoint), ("POST", "/v1/embeddings"))
                self.assertEqual(headers["Authorization"], "Bearer fixture-secret")
                self.assertEqual(headers["Content-Type"], "application/json")
                self.assertEqual(
                    json.loads(raw),
                    {
                        "input": self.batch["texts"],
                        "model": "mistral-embed",
                        "encoding_format": "float",
                    },
                )
                self.assertEqual(
                    result,
                    {
                        "model": "mistral-embed",
                        "total_tokens": 19,
                        "embeddings": [[-0.5] * 1024, [0.25] * 1024],
                    },
                )
                self.connection.close.assert_called_once()

    def test_rejects_bad_provider_results(self):
        def invalid():
            yield b"not-json"
            yield b"[]"
            for fields in (
                {"model": "other"},
                {"data": []},
                {"usage": None},
                {"usage": {}},
                {"usage": {"total_tokens": -1}},
                {"usage": {"total_tokens": True}},
            ):
                yield json.dumps(upstream() | fields).encode()
            for fields in (
                {"index": 0},
                {"index": 2},
                {"index": -1},
                {"index": True},
                {"embedding": []},
                {"embedding": [0] * 1024},
            ):
                payload = upstream()
                payload["data"][0].update(fields)
                yield json.dumps(payload).encode()
            for value in (None, "0.5", True, math.nan, math.inf, 1e100):
                payload = upstream()
                payload["data"][0]["embedding"][7] = value
                yield json.dumps(payload).encode()

        for raw in invalid():
            self.response.read.return_value = raw
            status, body = request(self.live, self.batch)
            self.assertEqual(status, 502)
            self.assertNotIn("embeddings", body)
        with patch.object(server, "MAX_RESPONSE", 5):
            self.assertEqual(request(self.live, self.batch)[0], 502)

    def test_no_retry_redirect_or_upstream_disclosure(self):
        for status, expected in (
            (307, 502),
            (400, 502),
            (401, 502),
            (413, 413),
            (429, 429),
            (500, 502),
        ):
            self.response.status = status
            self.response.read.return_value = (
                b'{"message":"fixture-secret private mail"}'
            )
            code, data = request(self.live, self.batch)
            self.assertEqual(code, expected)
            self.assertNotIn("fixture-secret", str(data))
        self.assertEqual(self.connection.request.call_count, 6)
        self.connection.request.side_effect = TimeoutError("private mail")
        status, data = request(self.live, self.batch)
        self.assertEqual(status, 502)
        self.assertNotIn("private mail", str(data))
        self.assertEqual(self.connection.close.call_count, 7)

    def test_saturated_worker_still_serves_health(self):
        started = threading.Barrier(3)
        release = threading.Event()

        def wait_for_response():
            started.wait(timeout=5)
            release.wait(timeout=5)
            return self.response

        self.connection.getresponse.side_effect = wait_for_response
        with ThreadPoolExecutor(max_workers=2) as pool:
            busy = [pool.submit(request, self.live, self.batch) for _ in range(2)]
            try:
                started.wait(timeout=5)
                self.assertEqual(request(self.live, self.batch)[0], 429)
                self.assertEqual(
                    request(self.live, path="/health", method="GET")[0], 200
                )
                self.assertEqual(self.connection.request.call_count, 2)
            finally:
                release.set()
            for future in busy:
                self.assertEqual(future.result()[0], 200)
        self.connection.getresponse.side_effect = None
        self.assertEqual(request(self.live, self.batch)[0], 200)

    def test_context_limit_maps_to_client_split(self):
        for status in (400, 422):
            self.response.status = status
            self.response.read.return_value = (
                b'{"message":"Maximum context length exceeded"}'
            )
            self.assertEqual(request(self.live, self.batch)[0], 413)

    def test_mock_is_deterministic_and_obeys_batch_limit(self):
        data = dict(self.batch, texts=["ä", "ß", "ä"])
        for mock in ("0", "1"):
            limited = app(
                MISTRAL_API_KEY="key",
                MISTRAL_MOCK_MODE=mock,
                MISTRAL_MAX_BATCH_CHARS="3",
            )
            self.assertEqual(request(limited, self.batch)[0], 413)
        status, result = request(limited, data)
        self.assertEqual(status, 200)
        a, b, duplicate = result["embeddings"]
        self.assertEqual(a, duplicate)
        self.assertNotEqual(a, b)
        self.assertEqual(len(a), 1024)
        self.assertAlmostEqual(math.hypot(*a), 1.0)
        self.assertEqual(result, request(app(MISTRAL_MOCK_MODE="1"), data)[1])
        self.https.assert_not_called()


if __name__ == "__main__":
    unittest.main()
