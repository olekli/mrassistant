"""Generate the launcher icon from simple geometry. Only Python's standard library is needed."""
import binascii
import struct
import zlib
from pathlib import Path


def word(value):
    return struct.pack(">I", value)


def png(size):
    def chunk(tag, data):
        return word(len(data)) + tag + data + word(binascii.crc32(tag + data))

    def pixel(x, y):
        dx, dy = max(0, abs(x - 0.5) - 0.24), max(0, abs(y - 0.5) - 0.24)
        if dx * dx + dy * dy > 0.18**2:
            return bytes(4)
        if 0.24 <= x < 0.76 and 0.30 <= y < 0.70:
            if x < 0.31 or x >= 0.69 or abs(0.55 - abs(x - 0.5) - y) < 0.051:
                return bytes((209, 224, 240, 255))
        if (x - 0.74) ** 2 + (y - 0.29) ** 2 < 0.081**2:
            return bytes((94, 212, 187, 255))
        return bytes((26, 34, 47, 255))

    raw = bytearray()
    for row in range(size):
        raw.append(0)
        for col in range(size):
            raw.extend(pixel((col + 0.5) / size, (row + 0.5) / size))
    data = word(size) * 2 + bytes((8, 6, 0, 0, 0))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", data)
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def icns():
    contents = bytearray()
    for code, size in [(b"icp4", 16), (b"icp5", 32), (b"icp6", 64),
                       (b"ic07", 128), (b"ic08", 256), (b"ic09", 512), (b"ic10", 1024)]:
        data = png(size)
        contents += code + word(8 + len(data)) + data
    return b"icns" + word(8 + len(contents)) + contents


if __name__ == "__main__":
    (Path(__file__).resolve().parents[1] / "examples/pilot/mrassistant.icns").write_bytes(icns())
