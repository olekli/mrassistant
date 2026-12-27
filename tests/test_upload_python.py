"""Use MRA_TEST_UPLOAD_PYTHON=/path/to/install to exercise a local WASI build."""

import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples/pilot"))

import install_upload_python as installer
import upload_python as decoder

RUNTIME = Path(os.environ.get("MRA_TEST_UPLOAD_PYTHON", decoder.RUNTIME)).resolve()


class DecoderContract(unittest.TestCase):
    def test_hash_verification_before_extraction(self):
        with tempfile.TemporaryDirectory() as temp:
            corrupt = Path(temp, "corrupt")
            corrupt.write_bytes(b"synthetic")
            with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
                installer.verified(installer.PYTHON, corrupt)

    def test_no_native_fallback_or_execution_on_invalid_requests(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(decoder.subprocess, "run") as run:
            with patch.object(decoder, "RUNTIME", Path(temp)):
                self.assertIn("problem", decoder.run(b"abc", "print(data)"))
            for code in ("   ", "a\0b", "Ä" * 4001, "\ud800", None):
                self.assertIn("problem", decoder.run(b"abc", code))
            self.assertIn("problem", decoder.run(bytes(decoder.MAX_INPUT + 1), "print(data)"))
            run.assert_not_called()


@unittest.skipUnless(
    "MRA_TEST_UPLOAD_PYTHON" in os.environ or (RUNTIME / "python.cwasm").is_file(),
    "install the pinned runtime to exercise WASI",
)
class IsolatedPython(unittest.TestCase):
    def setUp(self):
        runtime = patch.object(decoder, "RUNTIME", RUNTIME)
        runtime.start()
        self.addCleanup(runtime.stop)

    def test_arbitrary_bytes_and_custom_decoder(self):
        data = bytes(range(256))
        self.assertEqual(
            decoder.run(data, "print(data.hex())"), {"text": data.hex() + "\n", "truncated": False}
        )
        payload = struct.pack("<I", 123456) + "Grüße".encode("cp1252")
        code = 'import struct\nprint(struct.unpack_from("<I", data)[0], data[4:].decode("cp1252"))'
        self.assertEqual(decoder.run(payload, code)["text"], "123456 Grüße\n")

    def test_limit_parallel_workers(self):
        with decoder._SLOTS, decoder._SLOTS, patch.object(decoder.subprocess, "run") as run:
            self.assertIn("busy", decoder.run(b"", "pass")["problem"])
            run.assert_not_called()

    def test_exact_input_and_utf8_code_limits(self):
        code = 'print(len(data), data[-1])\n#'
        code += "ö" * ((decoder.MAX_CODE - len(code)) // 2)
        code += " " * (decoder.MAX_CODE - len(code.encode()))
        data = bytes(decoder.MAX_INPUT - 1) + b"\xff"
        self.assertEqual(decoder.run(data, code)["text"], f"{len(data)} 255\n")

    def test_no_environment_network_or_process_access(self):
        code = """
import os, sys
assert sys.platform == "wasi" and not os.environ
assert not hasattr(os, "fork") and not hasattr(os, "system")
try:
    import socket
    socket.socket()
except (ImportError, OSError, AttributeError):
    print("denied")
"""
        self.assertEqual(decoder.run(b"", code), {"text": "denied\n", "truncated": False})

    def test_only_read_only_stdlib_is_mounted(self):
        with tempfile.TemporaryDirectory() as temp:
            host_file = Path(temp, "private.txt")
            host_file.write_text("synthetic")
            code = f"""
import os
stdlib = "/usr/local/lib/python3.15/os.py"
assert open(stdlib, 'rb').read(1)
for path, mode in [({str(host_file)!r}, 'rb'), (stdlib, 'r+b'),
                   ("/usr/local/lib/../../../etc/passwd", "rb"), ("/tmp/out", "xb")]:
    try:
        open(path, mode).close()
    except OSError:
        print("denied")
"""
            self.assertEqual(decoder.run(b"", code), {"text": "denied\n" * 4, "truncated": False})

    def test_cpu_memory_wall_time_and_diagnostics(self):
        for code in ("while True: pass", "print(len(bytearray(128 * 1024**2)))",
                     "raise Exception('private data')", "syntax error"):
            result = decoder.run(b"", code)
            self.assertEqual(set(result), {"problem"})
            self.assertNotIn("private", result["problem"])
        with patch.object(decoder, "TIMEOUT", 0.4):
            self.assertIn("problem", decoder.run(b"", "import time; time.sleep(20)"))

    def test_bounded_output_and_printable_unicode(self):
        expected = "😸" * decoder.MAX_TEXT
        for n in (decoder.MAX_TEXT, 1_000_000):
            self.assertEqual(
                decoder.run(b"", f"print('😸'*{n},end='')"),
                {"text": expected, "truncated": n > decoder.MAX_TEXT},
            )
        dirty = b"\x00\x1bhello\r\n" + "\u202eworld".encode()
        self.assertEqual(
            decoder.run(dirty, "print(data.decode())"),
            {"text": "hello\nworld\n", "truncated": False},
        )


if __name__ == "__main__":
    unittest.main()
