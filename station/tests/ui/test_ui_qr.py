"""Tests for the pure-Python ISO/IEC 18004 QR encoder and netsetup status reader.

Includes an independent ISO/IEC 18004 verifier (using independent GF(256) arithmetic, BCH(15,5)
checking, zigzag bit extraction, block de-interleaving, and Reed-Solomon syndrome verification)
so every generated QR matrix and rendered PIL image is verified end-to-end.
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

import pytest
from PIL import Image

from laserstation.ui.network import (
    DEFAULT_NETSETUP_STATUS,
    MAX_STATUS_BYTES,
    NetworkInfo,
    NetworkStatusReader,
    read_network_info,
)
from laserstation.ui.qr import QrMatrix, encode_qr, render_qr_image, wifi_qr_payload

# ---------------------------------------------------- independent ISO/IEC 18004 verifier

# (data_codewords, ec_per_block, num_blocks, remainder_bits)
_ISO_TABLE_9: dict[tuple[int, str], tuple[int, int, int, int]] = {
    (1, "L"): (19, 7, 1, 0),
    (1, "M"): (16, 10, 1, 0),
    (2, "L"): (34, 10, 1, 7),
    (2, "M"): (28, 16, 1, 7),
    (3, "L"): (55, 15, 1, 7),
    (3, "M"): (44, 26, 1, 7),
    (4, "L"): (80, 20, 1, 7),
    (4, "M"): (64, 18, 2, 7),
    (5, "L"): (108, 26, 1, 7),
    (5, "M"): (86, 24, 2, 7),
    (6, "L"): (136, 18, 2, 7),
    (6, "M"): (108, 16, 4, 7),
}

_ISO_ALIGN: dict[int, tuple[int, ...]] = {
    1: (),
    2: (6, 18),
    3: (6, 22),
    4: (6, 26),
    5: (6, 30),
    6: (6, 34),
}

_ISO_ECC_MAP = {0b01: "L", 0b00: "M", 0b11: "Q", 0b10: "H"}


def _gf256_mul(a: int, b: int) -> int:
    """Independent peasant multiplication in GF(256) modulo 0x11D."""
    res = 0
    for _ in range(8):
        if b & 1:
            res ^= a
        carry = a & 0x80
        a = (a << 1) & 0xFF
        if carry:
            a ^= 0x1D
        b >>= 1
    return res


def _gf256_pow_alpha(exp: int) -> int:
    val = 1
    for _ in range(exp % 255):
        val = _gf256_mul(val, 2)
    return val


def _rs_syndromes(codeword: Sequence[int], ec_len: int) -> list[int]:
    """Evaluate codeword polynomial at alpha^0 .. alpha^(ec_len - 1)."""
    out: list[int] = []
    for k in range(ec_len):
        root = _gf256_pow_alpha(k)
        acc = 0
        for byte in codeword:
            acc = _gf256_mul(acc, root) ^ byte
        out.append(acc)
    return out


def _mask_bit(mask: int, r: int, c: int) -> bool:
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return (r // 2 + c // 3) % 2 == 0
    if mask == 5:
        return (r * c) % 2 + (r * c) % 3 == 0
    if mask == 6:
        return ((r * c) % 2 + (r * c) % 3) % 2 == 0
    if mask == 7:
        return ((r + c) % 2 + (r * c) % 3) % 2 == 0
    raise AssertionError(f"bad mask {mask}")


def _verify_and_decode_qr(matrix: QrMatrix) -> tuple[int, str, int, str]:
    """Verify every ISO/IEC 18004 structural/ECC invariant and decode UTF-8 Byte-mode text.

    Returns ``(version, ecc_level, mask, decoded_text)``.
    """
    size = len(matrix)
    assert size >= 21
    assert (size - 17) % 4 == 0
    assert all(len(row) == size for row in matrix)
    version = (size - 17) // 4
    assert 1 <= version <= 6

    func = [[False] * size for _ in range(size)]

    # 1. Finder patterns (7x7) and separators (1-module light border).
    for r0, c0 in ((0, 0), (0, size - 7), (size - 7, 0)):
        cr, cc = r0 + 3, c0 + 3
        for dr in range(-4, 5):
            for dc in range(-4, 5):
                r, c = cr + dr, cc + dc
                if 0 <= r < size and 0 <= c < size:
                    expected = max(abs(dr), abs(dc)) in (0, 1, 3)
                    assert matrix[r][c] is expected, f"finder mismatch at ({r}, {c})"
                    func[r][c] = True

    # 2. Timing patterns (row 6 and col 6).
    for i in range(8, size - 8):
        assert matrix[6][i] is (i % 2 == 0), f"row timing mismatch at {i}"
        assert matrix[i][6] is (i % 2 == 0), f"col timing mismatch at {i}"
        func[6][i] = True
        func[i][6] = True

    # 3. Alignment patterns (5x5).
    coords = _ISO_ALIGN[version]
    if coords:
        last = coords[-1]
        for cy in coords:
            for cx in coords:
                if (cy == 6 and cx == 6) or (cy == 6 and cx == last) or (cy == last and cx == 6):
                    continue
                for dr in range(-2, 3):
                    for dc in range(-2, 3):
                        expected = max(abs(dr), abs(dc)) != 1
                        assert matrix[cy + dr][cx + dc] is expected, (
                            f"alignment mismatch at ({cy + dr}, {cx + dc})"
                        )
                        func[cy + dr][cx + dc] = True

    # 4. Dark module at (4*version + 9, 8).
    assert matrix[4 * version + 9][8] is True
    func[4 * version + 9][8] = True

    # 5. Format information (both copies must match and pass BCH(15, 5)).
    primary_coords = (
        (8, 0),
        (8, 1),
        (8, 2),
        (8, 3),
        (8, 4),
        (8, 5),
        (8, 7),
        (8, 8),
        (7, 8),
        (5, 8),
        (4, 8),
        (3, 8),
        (2, 8),
        (1, 8),
        (0, 8),
    )
    secondary_coords = (
        (size - 1, 8),
        (size - 2, 8),
        (size - 3, 8),
        (size - 4, 8),
        (size - 5, 8),
        (size - 6, 8),
        (size - 7, 8),
        (8, size - 8),
        (8, size - 7),
        (8, size - 6),
        (8, size - 5),
        (8, size - 4),
        (8, size - 3),
        (8, size - 2),
        (8, size - 1),
    )
    fmt1 = 0
    fmt2 = 0
    for (pr, pc), (sr, sc) in zip(primary_coords, secondary_coords, strict=True):
        fmt1 = (fmt1 << 1) | int(matrix[pr][pc])
        fmt2 = (fmt2 << 1) | int(matrix[sr][sc])
        func[pr][pc] = True
        func[sr][sc] = True
    assert fmt1 == fmt2, f"format info copies differ: {fmt1:#017b} vs {fmt2:#017b}"

    unmasked_fmt = fmt1 ^ 0b101010000010010
    rem = unmasked_fmt
    for bit in range(14, 9, -1):
        if rem & (1 << bit):
            rem ^= 0b10100110111 << (bit - 10)
    assert rem == 0, f"BCH(15, 5) syndrome non-zero: {rem:#b}"

    ecc_bits = (unmasked_fmt >> 13) & 0b11
    mask = (unmasked_fmt >> 10) & 0b111
    level = _ISO_ECC_MAP[ecc_bits]
    assert level in ("L", "M")

    # 6. Extract data+EC bitstream in reverse zigzag, unmasking non-function modules.
    bits: list[int] = []
    upward = True
    right = size - 1
    while right > 0:
        if right == 6:
            right -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for c in (right, right - 1):
                if not func[r][c]:
                    val = matrix[r][c] ^ _mask_bit(mask, r, c)
                    bits.append(int(val))
        upward = not upward
        right -= 2

    data_total, ec_per_block, num_blocks, rem_bits = _ISO_TABLE_9[(version, level)]
    total_cw = data_total + ec_per_block * num_blocks
    assert len(bits) == total_cw * 8 + rem_bits
    assert all(b == 0 for b in bits[total_cw * 8 :])

    stream = [sum(bits[i * 8 + b] << (7 - b) for b in range(8)) for i in range(total_cw)]

    # 7. De-interleave blocks and verify all RS syndromes == 0.
    block_data_len = data_total // num_blocks
    data_blocks = [
        [stream[i * num_blocks + b] for i in range(block_data_len)] for b in range(num_blocks)
    ]
    ec_offset = data_total
    ec_blocks = [
        [stream[ec_offset + i * num_blocks + b] for i in range(ec_per_block)]
        for b in range(num_blocks)
    ]
    for b_idx, (d_blk, e_blk) in enumerate(zip(data_blocks, ec_blocks, strict=True)):
        syndromes = _rs_syndromes([*d_blk, *e_blk], ec_per_block)
        assert syndromes == [0] * ec_per_block, (
            f"V{version}-{level} block {b_idx} non-zero RS syndromes: {syndromes}"
        )

    # 8. Decode Byte-mode payload and verify padding bytes.
    raw_data = [byte for blk in data_blocks for byte in blk]
    data_bits = [(byte >> shift) & 1 for byte in raw_data for shift in range(7, -1, -1)]
    mode = sum(data_bits[i] << (3 - i) for i in range(4))
    assert mode == 0b0100, f"expected byte mode 0100, got {mode:04b}"
    length = sum(data_bits[4 + i] << (7 - i) for i in range(8))
    payload = bytes(
        sum(data_bits[12 + i * 8 + b] << (7 - b) for b in range(8)) for i in range(length)
    )

    used_bits = 12 + length * 8
    term_len = min(4, len(data_bits) - used_bits)
    assert all(b == 0 for b in data_bits[used_bits : used_bits + term_len])
    pad_start = ((used_bits + term_len + 7) // 8) * 8
    assert all(b == 0 for b in data_bits[used_bits + term_len : pad_start])
    pad_bytes = [
        sum(data_bits[pos + b] << (7 - b) for b in range(8))
        for pos in range(pad_start, len(data_bits), 8)
    ]
    expected_pads = [0xEC if i % 2 == 0 else 0x11 for i in range(len(pad_bytes))]
    assert pad_bytes == expected_pads

    return version, level, mask, payload.decode("utf-8")


def _extract_matrix_from_image(
    img: Image.Image, *, quiet_modules: int = 2, dark: tuple[int, int, int] = (0, 0, 0)
) -> QrMatrix:
    """Recover the QR boolean matrix from a rendered square PIL image."""
    w, h = img.size
    assert w == h
    # Detect module scale from the top-left finder's first dark run (7 modules wide).
    light = img.getpixel((0, 0))
    # Scan along the first row that contains a dark pixel.
    first_dark_y = next(y for y in range(h) if any(img.getpixel((x, y)) == dark for x in range(w)))
    first_dark_x = next(x for x in range(w) if img.getpixel((x, first_dark_y)) == dark)
    run_end = next(x for x in range(first_dark_x, w) if img.getpixel((x, first_dark_y)) != dark)
    finder_px = run_end - first_dark_x
    assert finder_px % 7 == 0
    scale = finder_px // 7
    assert first_dark_x == quiet_modules * scale
    assert first_dark_y == quiet_modules * scale
    assert w % scale == 0
    total = w // scale
    size = total - 2 * quiet_modules
    # Verify every module block is completely crisp (uniform color).
    for my in range(total):
        for mx in range(total):
            color = img.getpixel((mx * scale, my * scale))
            for dy in range(scale):
                for dx in range(scale):
                    assert img.getpixel((mx * scale + dx, my * scale + dy)) == color
    # Verify quiet zone is all light.
    for my in range(total):
        for mx in range(total):
            if (
                mx < quiet_modules
                or my < quiet_modules
                or mx >= total - quiet_modules
                or my >= total - quiet_modules
            ):
                assert img.getpixel((mx * scale, my * scale)) == light
    return tuple(
        tuple(
            img.getpixel(((c + quiet_modules) * scale, (r + quiet_modules) * scale)) == dark
            for c in range(size)
        )
        for r in range(size)
    )


# ---------------------------------------------------------------------------- QR tests


@pytest.mark.parametrize(
    ("level", "length", "expected_version"),
    [
        ("L", 0, 1),
        ("L", 17, 1),
        ("L", 18, 2),
        ("L", 32, 2),
        ("L", 33, 3),
        ("L", 53, 3),
        ("L", 54, 4),
        ("L", 78, 4),
        ("L", 79, 5),
        ("L", 106, 5),
        ("L", 107, 6),
        ("L", 134, 6),
        ("M", 0, 1),
        ("M", 14, 1),
        ("M", 15, 2),
        ("M", 26, 2),
        ("M", 27, 3),
        ("M", 42, 3),
        ("M", 43, 4),
        ("M", 62, 4),
        ("M", 63, 5),
        ("M", 84, 5),
        ("M", 85, 6),
        ("M", 106, 6),
    ],
)
def test_encode_qr_versions_1_through_6_pass_full_iso_and_rs_verification(
    level: Literal["L", "M"], length: int, expected_version: int
) -> None:
    text = "".join(chr(ord("A") + (i % 26)) for i in range(length))
    matrix = encode_qr(text, level=level)
    assert len(matrix) == 17 + 4 * expected_version
    version, decoded_level, _mask, decoded_text = _verify_and_decode_qr(matrix)
    assert version == expected_version
    assert decoded_level == level
    assert decoded_text == text


@pytest.mark.parametrize(
    "payload",
    [
        "WIFI:S:B4-Laser-Setup;T:nopass;;",
        "WIFI:S:B4-Laser-Setup;T:WPA;P:laser-1234;;",
        "http://192.168.1.42",
        "http://laser-pi.local",
        "http://10.42.0.1",
        "Cafe-☕-UTF8",
    ],
)
def test_encode_qr_real_station_payloads_and_utf8(payload: str) -> None:
    for level in ("L", "M"):
        matrix = encode_qr(payload, level=level)  # type: ignore[arg-type]
        _v, got_level, _m, decoded = _verify_and_decode_qr(matrix)
        assert got_level == level
        assert decoded == payload


def test_encode_qr_rejects_oversized_payload_or_bad_level() -> None:
    with pytest.raises(ValueError, match="exceeds Version 6"):
        encode_qr("x" * 135, level="L")
    with pytest.raises(ValueError, match="exceeds Version 6"):
        encode_qr("x" * 107, level="M")
    with pytest.raises(ValueError, match="Unsupported"):
        encode_qr("hi", level="H")  # type: ignore[arg-type]


def test_wifi_qr_payload_formats_open_wpa_and_escapes_special_chars() -> None:
    assert wifi_qr_payload("B4-Laser-Setup") == "WIFI:S:B4-Laser-Setup;T:nopass;;"
    assert wifi_qr_payload("B4-Laser-Setup", "") == "WIFI:S:B4-Laser-Setup;T:nopass;;"
    assert wifi_qr_payload("MyHomeWiFi", "hunter2") == "WIFI:S:MyHomeWiFi;T:WPA;P:hunter2;;"
    assert (
        wifi_qr_payload(r'A\B;C,D:E"F', r'p\w;1,2:3"4')
        == r"WIFI:S:A\\B\;C\,D\:E\"F;T:WPA;P:p\\w\;1\,2\:3\"4;;"
    )


def test_render_qr_image_sizing_scale_preference_and_pixel_decode() -> None:
    # 32-byte hotspot string: V3-M (33 modules) vs V2-L (29 modules) with quiet=2.
    # At max_px=96: M gives scale 2 (66px), L gives scale 3 (87px) -> L wins for larger modules.
    hotspot = "WIFI:S:B4-Laser-Setup;T:nopass;;"
    img_96 = render_qr_image(hotspot, max_px=96, quiet_modules=2)
    assert img_96.mode == "RGB"
    assert img_96.size == (87, 87)
    version, level, _mask, decoded = _verify_and_decode_qr(_extract_matrix_from_image(img_96))
    assert (version, level, decoded) == (2, "L", hotspot)

    # At max_px=99: both V3-M (33*3=99) and V2-L (29*3=87) give scale 3 -> M wins (stronger ECC).
    img_99 = render_qr_image(hotspot, max_px=99, quiet_modules=2)
    assert img_99.size == (99, 99)
    version, level, _mask, decoded = _verify_and_decode_qr(_extract_matrix_from_image(img_99))
    assert (version, level, decoded) == (3, "M", hotspot)

    # Payload exceeding V6-M (106 bytes) but fitting V6-L (134 bytes) falls back cleanly to L.
    long_text = "L" * 120
    img_long = render_qr_image(long_text, max_px=100, quiet_modules=2)
    assert img_long.size == (90, 90)
    version, level, _mask, decoded = _verify_and_decode_qr(_extract_matrix_from_image(img_long))
    assert (version, level, decoded) == (6, "L", long_text)

    with pytest.raises(ValueError, match="does not fit"):
        render_qr_image(hotspot, max_px=20, quiet_modules=2)
    with pytest.raises(ValueError, match="max_px"):
        render_qr_image("hi", max_px=0)
    with pytest.raises(ValueError, match="quiet_modules"):
        render_qr_image("hi", max_px=80, quiet_modules=-1)


# ------------------------------------------------------------------ netsetup status tests


def test_read_network_info_parses_hotspot_and_connected_contract(tmp_path: Path) -> None:
    assert str(DEFAULT_NETSETUP_STATUS).replace("\\", "/") == "/run/laser-netsetup/status.json"
    path = tmp_path / "status.json"
    assert read_network_info(path) is None

    hotspot_doc = {
        "version": 1,
        "mode": "hotspot",
        "ssid": "B4-Laser-Setup",
        "hotspot_password": "",
        "portal_ip": "10.42.0.1",
        "portal_url": "http://10.42.0.1",
        "wifi_qr": "WIFI:S:B4-Laser-Setup;T:nopass;;",
        "hostname": "laser-pi",
        "lan_url": "http://laser-pi.local",
        "ip4": None,
        "connection": None,
        "interface": "wlan0",
        "updated_at": "2026-12-10T11:00:00Z",
    }
    path.write_text(json.dumps(hotspot_doc), encoding="utf-8")
    assert read_network_info(path) == NetworkInfo(
        mode="hotspot",
        ssid="B4-Laser-Setup",
        hotspot_password="",
        portal_ip="10.42.0.1",
        wifi_qr="WIFI:S:B4-Laser-Setup;T:nopass;;",
        hostname="laser-pi",
        lan_url="http://laser-pi.local",
        ip4="",
        connection="",
    )

    connected_doc = {
        "version": 1,
        "mode": "connected",
        "ssid": "MyHomeWiFi",
        "hotspot_password": "",
        "portal_ip": "10.42.0.1",
        "portal_url": "http://10.42.0.1",
        "wifi_qr": "",
        "hostname": "laser-pi",
        "lan_url": "http://laser-pi.local",
        "ip4": "192.168.1.42",
        "connection": "wifi",
        "interface": "wlan0",
        "updated_at": "2026-12-10T11:05:00Z",
    }
    path.write_text(json.dumps(connected_doc), encoding="utf-8")
    assert read_network_info(path) == NetworkInfo(
        mode="connected",
        ssid="MyHomeWiFi",
        hotspot_password="",
        portal_ip="10.42.0.1",
        wifi_qr="",
        hostname="laser-pi",
        lan_url="http://laser-pi.local",
        ip4="192.168.1.42",
        connection="wifi",
    )


def test_read_network_info_handles_malformed_oversized_and_unknown(tmp_path: Path) -> None:
    path = tmp_path / "status.json"
    path.write_text("{not json", encoding="utf-8")
    assert read_network_info(path) is None

    path.write_text("[1, 2, 3]", encoding="utf-8")
    assert read_network_info(path) is None

    path.write_bytes(b"\xff\xfe\xfd")
    assert read_network_info(path) is None

    path.write_text('{"mode": "booting", "hostname": "shop-pi"}', encoding="utf-8")
    info = read_network_info(path)
    assert info == NetworkInfo(
        mode="unknown",
        hostname="shop-pi",
        lan_url="http://shop-pi.local",
    )

    path.write_bytes(b" " * (MAX_STATUS_BYTES + 1))
    assert read_network_info(path) is None


def test_network_status_reader_caches_by_mtime_and_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "status.json"
    reader = NetworkStatusReader(path)
    assert reader.read() is None

    reads = 0
    real_read = read_network_info

    def counting_read(p: str | Path = DEFAULT_NETSETUP_STATUS) -> NetworkInfo | None:
        nonlocal reads
        reads += 1
        return real_read(p)

    monkeypatch.setattr("laserstation.ui.network.read_network_info", counting_read)

    path.write_text(json.dumps({"mode": "hotspot", "ssid": "B4-Laser-Setup"}), encoding="utf-8")
    first = reader.read()
    assert first is not None
    assert first.mode == "hotspot"
    assert reads == 1
    assert reader.read() == first
    assert reads == 1  # served from cache

    # Updating contents/mtime invalidates the cache.
    path.write_text(
        json.dumps({"mode": "connected", "ip4": "192.168.1.50", "ssid": "Shop"}),
        encoding="utf-8",
    )
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    second = reader.read()
    assert second is not None
    assert second.mode == "connected"
    assert second.ip4 == "192.168.1.50"
    assert reads == 2

    # Oversized file returns None without invoking JSON parsing.
    path.write_bytes(b"x" * (MAX_STATUS_BYTES + 10))
    assert reader.read() is None
    assert reads == 2

    # Unlinked file resets cache cleanly to None.
    path.unlink()
    assert reader.read() is None
