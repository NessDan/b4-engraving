"""Pure-Python ISO/IEC 18004 Byte-mode QR code encoder (Versions 1-6, ECC levels L and M).

Uses only the Python standard library and Pillow (``PIL.Image``). Designed for crisp,
nearest-neighbor QR rendering on small displays such as the 240 x 135 Mini PiTFT without
adding any external package dependency.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from PIL import Image

EccLevel = Literal["L", "M"]
QrMatrix = tuple[tuple[bool, ...], ...]
RGB = tuple[int, int, int]

# ------------------------------------------------------------------ GF(256) & Reed-Solomon

_GF_POLY = 0x11D  # x^8 + x^4 + x^3 + x^2 + 1 (ISO/IEC 18004 Annex A)


def _build_gf_tables() -> tuple[tuple[int, ...], tuple[int, ...]]:
    exp = [0] * 512
    log = [0] * 256
    val = 1
    for i in range(255):
        exp[i] = val
        log[val] = i
        val <<= 1
        if val & 0x100:
            val ^= _GF_POLY
    for i in range(255, 512):
        exp[i] = exp[i - 255]
    return tuple(exp), tuple(log)


_GF_EXP, _GF_LOG = _build_gf_tables()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree: int) -> tuple[int, ...]:
    """Reed-Solomon generator polynomial of ``degree`` over GF(256), highest degree first."""
    poly = [1]
    for i in range(degree):
        factor = _GF_EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coeff in enumerate(poly):
            nxt[j] ^= coeff
            nxt[j + 1] ^= _gf_mul(coeff, factor)
        poly = nxt
    return tuple(poly)


def _rs_remainder(data: Sequence[int], ec_len: int) -> list[int]:
    """Reed-Solomon error correction codewords for ``data`` using degree-``ec_len`` generator."""
    gen = _rs_generator(ec_len)
    rem = [*data, *([0] * ec_len)]
    for i in range(len(data)):
        lead = rem[i]
        if lead != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], lead)
    return rem[len(data) :]


# --------------------------------------------------------------- ISO/IEC 18004 version data


@dataclass(frozen=True)
class _VersionSpec:
    version: int
    level: EccLevel
    data_codewords: int
    ec_per_block: int
    blocks: int
    remainder_bits: int

    @property
    def size(self) -> int:
        return 17 + 4 * self.version

    @property
    def max_bytes(self) -> int:
        # Byte mode header for V1-V9: 4-bit mode (0100) + 8-bit length = 12 bits;
        # up to 4 terminator bits fit in the remaining 4 bits of the second byte.
        return self.data_codewords - 2


# ISO/IEC 18004 Table 9 (Versions 1-6, ECC levels L and M).
_VERSION_SPECS: dict[tuple[int, EccLevel], _VersionSpec] = {
    (1, "L"): _VersionSpec(1, "L", data_codewords=19, ec_per_block=7, blocks=1, remainder_bits=0),
    (1, "M"): _VersionSpec(1, "M", data_codewords=16, ec_per_block=10, blocks=1, remainder_bits=0),
    (2, "L"): _VersionSpec(2, "L", data_codewords=34, ec_per_block=10, blocks=1, remainder_bits=7),
    (2, "M"): _VersionSpec(2, "M", data_codewords=28, ec_per_block=16, blocks=1, remainder_bits=7),
    (3, "L"): _VersionSpec(3, "L", data_codewords=55, ec_per_block=15, blocks=1, remainder_bits=7),
    (3, "M"): _VersionSpec(3, "M", data_codewords=44, ec_per_block=26, blocks=1, remainder_bits=7),
    (4, "L"): _VersionSpec(4, "L", data_codewords=80, ec_per_block=20, blocks=1, remainder_bits=7),
    (4, "M"): _VersionSpec(4, "M", data_codewords=64, ec_per_block=18, blocks=2, remainder_bits=7),
    (5, "L"): _VersionSpec(5, "L", data_codewords=108, ec_per_block=26, blocks=1, remainder_bits=7),
    (5, "M"): _VersionSpec(5, "M", data_codewords=86, ec_per_block=24, blocks=2, remainder_bits=7),
    (6, "L"): _VersionSpec(6, "L", data_codewords=136, ec_per_block=18, blocks=2, remainder_bits=7),
    (6, "M"): _VersionSpec(6, "M", data_codewords=108, ec_per_block=16, blocks=4, remainder_bits=7),
}

# ISO/IEC 18004 Annex E Table E.1 (alignment pattern center coordinates for Versions 1-6).
_ALIGNMENT_POSITIONS: dict[int, tuple[int, ...]] = {
    1: (),
    2: (6, 18),
    3: (6, 22),
    4: (6, 26),
    5: (6, 30),
    6: (6, 34),
}

# Format info ECC indicator bits (ISO/IEC 18004 Table 12): L=01, M=00.
_ECC_BITS: dict[EccLevel, int] = {"L": 0b01, "M": 0b00}
_FORMAT_BCH_POLY = 0b10100110111
_FORMAT_MASK = 0b101010000010010

# Mask pattern predicates (ISO/IEC 18004 Table 10).
_MASKS: tuple[Callable[[int, int], bool], ...] = (
    lambda r, c: (r + c) % 2 == 0,
    lambda r, _c: r % 2 == 0,
    lambda _r, c: c % 3 == 0,
    lambda r, c: (r + c) % 3 == 0,
    lambda r, c: (r // 2 + c // 3) % 2 == 0,
    lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
    lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
    lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0,
)

_FINDER_PAT_A = (True, False, True, True, True, False, True, False, False, False, False)
_FINDER_PAT_B = (False, False, False, False, True, False, True, True, True, False, True)


def _select_spec(byte_len: int, level: EccLevel) -> _VersionSpec:
    if level not in _ECC_BITS:
        raise ValueError(f"Unsupported QR error correction level: {level!r}")
    for version in range(1, 7):
        spec = _VERSION_SPECS[(version, level)]
        if byte_len <= spec.max_bytes:
            return spec
    raise ValueError(
        f"QR payload of {byte_len} bytes exceeds Version 6 capacity for level {level}."
    )


def _encode_data_codewords(payload: bytes, spec: _VersionSpec) -> list[int]:
    bits: list[int] = []

    def append_bits(value: int, count: int) -> None:
        for shift in range(count - 1, -1, -1):
            bits.append((value >> shift) & 1)

    append_bits(0b0100, 4)  # Byte mode indicator
    append_bits(len(payload), 8)  # 8-bit character count (Versions 1-9)
    for byte in payload:
        append_bits(byte, 8)

    capacity_bits = spec.data_codewords * 8
    terminator = min(4, capacity_bits - len(bits))
    bits.extend([0] * terminator)
    while len(bits) % 8 != 0:
        bits.append(0)

    codewords = [sum(bits[i + b] << (7 - b) for b in range(8)) for i in range(0, len(bits), 8)]
    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(codewords) < spec.data_codewords:
        codewords.append(pad_bytes[pad_idx])
        pad_idx ^= 1
    return codewords


def _interleave_codewords(data: Sequence[int], spec: _VersionSpec) -> list[int]:
    block_size = spec.data_codewords // spec.blocks
    data_blocks = [list(data[i * block_size : (i + 1) * block_size]) for i in range(spec.blocks)]
    ec_blocks = [_rs_remainder(block, spec.ec_per_block) for block in data_blocks]

    out: list[int] = []
    for i in range(block_size):
        for block in data_blocks:
            out.append(block[i])
    for i in range(spec.ec_per_block):
        for ec in ec_blocks:
            out.append(ec[i])
    return out


def _format_bits(level: EccLevel, mask: int) -> int:
    """15-bit BCH(15, 5) format information word XORed with ``_FORMAT_MASK``."""
    data = (_ECC_BITS[level] << 3) | mask
    rem = data << 10
    for bit in range(14, 9, -1):
        if rem & (1 << bit):
            rem ^= _FORMAT_BCH_POLY << (bit - 10)
    return ((data << 10) | rem) ^ _FORMAT_MASK


def _build_base_matrix(spec: _VersionSpec) -> tuple[list[list[bool]], list[list[bool]]]:
    """Place all fixed function patterns and reserve format info areas."""
    size = spec.size
    modules = [[False] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, dark: bool) -> None:
        modules[r][c] = dark
        is_func[r][c] = True

    # Three 7x7 finder patterns with 1-module white separators.
    for r0, c0 in ((0, 0), (0, size - 7), (size - 7, 0)):
        cr, cc = r0 + 3, c0 + 3
        for dr in range(-4, 5):
            for dc in range(-4, 5):
                r, c = cr + dr, cc + dc
                if 0 <= r < size and 0 <= c < size:
                    dist = max(abs(dr), abs(dc))
                    set_func(r, c, dist in (0, 1, 3))

    # Timing patterns (row 6 and column 6 between finder separators).
    for i in range(8, size - 8):
        dark = i % 2 == 0
        set_func(6, i, dark)
        set_func(i, 6, dark)

    # Alignment patterns (5x5), skipping positions that overlap finders.
    coords = _ALIGNMENT_POSITIONS[spec.version]
    if coords:
        last = coords[-1]
        for cy in coords:
            for cx in coords:
                if (cy == 6 and cx == 6) or (cy == 6 and cx == last) or (cy == last and cx == 6):
                    continue
                for dr in range(-2, 3):
                    for dc in range(-2, 3):
                        set_func(cy + dr, cx + dc, max(abs(dr), abs(dc)) != 1)

    # Reserve both 15-bit format info strips as function modules.
    for r, c in _format_coords_primary():
        set_func(r, c, False)
    for r, c in _format_coords_secondary(size):
        set_func(r, c, False)

    # Always-dark module at (4 * version + 9, 8).
    set_func(4 * spec.version + 9, 8, True)

    return modules, is_func


def _format_coords_primary() -> tuple[tuple[int, int], ...]:
    """Top-left format coordinates from MSB (bit 14) to LSB (bit 0)."""
    return (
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


def _format_coords_secondary(size: int) -> tuple[tuple[int, int], ...]:
    """Bottom-left / top-right format coordinates from MSB (bit 14) to LSB (bit 0)."""
    return (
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


def _write_format_bits(modules: list[list[bool]], level: EccLevel, mask: int) -> None:
    size = len(modules)
    bits = _format_bits(level, mask)
    primary = _format_coords_primary()
    secondary = _format_coords_secondary(size)
    for idx in range(15):
        dark = bool((bits >> (14 - idx)) & 1)
        pr, pc = primary[idx]
        sr, sc = secondary[idx]
        modules[pr][pc] = dark
        modules[sr][sc] = dark


def _place_data_bits(
    modules: list[list[bool]],
    is_func: Sequence[Sequence[bool]],
    codewords: Sequence[int],
    remainder_bits: int,
) -> None:
    size = len(modules)
    bits: list[bool] = []
    for cw in codewords:
        for shift in range(7, -1, -1):
            bits.append(bool((cw >> shift) & 1))
    bits.extend([False] * remainder_bits)

    bit_idx = 0
    upward = True
    right = size - 1
    while right > 0:
        if right == 6:
            right -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for c in (right, right - 1):
                if not is_func[r][c]:
                    modules[r][c] = bits[bit_idx]
                    bit_idx += 1
        upward = not upward
        right -= 2

    if bit_idx != len(bits):
        raise AssertionError(f"QR bit placement mismatch: placed {bit_idx}, expected {len(bits)}")


def _apply_mask(
    base: Sequence[Sequence[bool]],
    is_func: Sequence[Sequence[bool]],
    level: EccLevel,
    mask: int,
) -> list[list[bool]]:
    size = len(base)
    pred = _MASKS[mask]
    masked = [
        [
            (not base[r][c]) if (not is_func[r][c] and pred(r, c)) else base[r][c]
            for c in range(size)
        ]
        for r in range(size)
    ]
    _write_format_bits(masked, level, mask)
    return masked


def _line_penalty(line: Sequence[bool]) -> int:
    penalty = 0
    # Rule 1: runs of 5+ identical modules.
    run_color = line[0]
    run_len = 1
    for cell in line[1:]:
        if cell == run_color:
            run_len += 1
        else:
            if run_len >= 5:
                penalty += run_len - 2
            run_color = cell
            run_len = 1
    if run_len >= 5:
        penalty += run_len - 2

    # Rule 3: 1:1:3:1:1 finder-like pattern with 4 light modules on either side.
    n = len(line)
    for i in range(n - 10):
        window = tuple(line[i : i + 11])
        if window in (_FINDER_PAT_A, _FINDER_PAT_B):
            penalty += 40
    return penalty


def _penalty_score(modules: Sequence[Sequence[bool]]) -> int:
    """ISO/IEC 18004 Table 11 4-rule mask penalty score."""
    size = len(modules)
    score = 0

    # Rules 1 & 3 across rows and columns.
    for r in range(size):
        score += _line_penalty(modules[r])
    for c in range(size):
        col = [modules[r][c] for r in range(size)]
        score += _line_penalty(col)

    # Rule 2: 2x2 blocks of identical color.
    for r in range(size - 1):
        row = modules[r]
        nxt = modules[r + 1]
        for c in range(size - 1):
            v = row[c]
            if v == row[c + 1] == nxt[c] == nxt[c + 1]:
                score += 3

    # Rule 4: dark module balance relative to 50%.
    dark = sum(cell for row in modules for cell in row)
    total = size * size
    score += (abs(dark * 20 - total * 10) // total) * 10
    return score


def encode_qr(text: str, *, level: EccLevel = "M") -> QrMatrix:
    """Encode ``text`` (UTF-8 Byte mode) into a QR boolean matrix (``True`` = dark module)."""
    payload = text.encode("utf-8")
    spec = _select_spec(len(payload), level)
    data = _encode_data_codewords(payload, spec)
    codewords = _interleave_codewords(data, spec)
    base, is_func = _build_base_matrix(spec)
    _place_data_bits(base, is_func, codewords, spec.remainder_bits)

    best_matrix: list[list[bool]] | None = None
    best_penalty = 1 << 60
    for mask in range(8):
        candidate = _apply_mask(base, is_func, level, mask)
        penalty = _penalty_score(candidate)
        if penalty < best_penalty:
            best_penalty = penalty
            best_matrix = candidate

    assert best_matrix is not None
    return tuple(tuple(row) for row in best_matrix)


def render_qr_image(
    text: str,
    *,
    max_px: int,
    quiet_modules: int = 2,
    dark: RGB = (0, 0, 0),
    light: RGB = (255, 255, 255),
) -> Image.Image:
    """Render ``text`` as a crisp square RGB QR image fitting within ``max_px`` pixels.

    Prefers ECC level ``"M"`` and switches to ``"L"`` when ``"L"`` fits in a smaller QR
    version that yields a larger integer pixel scale (or when ``"M"`` exceeds Version 6).
    """
    if max_px <= 0:
        raise ValueError("max_px must be positive.")
    if quiet_modules < 0:
        raise ValueError("quiet_modules must be non-negative.")

    matrix_m: QrMatrix | None = None
    try:
        matrix_m = encode_qr(text, level="M")
    except ValueError:
        matrix_m = None

    matrix_l: QrMatrix | None = None
    try:
        matrix_l = encode_qr(text, level="L")
    except ValueError:
        matrix_l = None

    if matrix_m is None and matrix_l is None:
        raise ValueError("QR payload exceeds Version 6 capacity.")

    chosen: QrMatrix
    if matrix_m is None:
        assert matrix_l is not None
        chosen = matrix_l
    elif matrix_l is None:
        chosen = matrix_m
    else:
        total_m = len(matrix_m) + 2 * quiet_modules
        total_l = len(matrix_l) + 2 * quiet_modules
        scale_m = max_px // total_m
        scale_l = max_px // total_l
        chosen = matrix_l if len(matrix_l) < len(matrix_m) and scale_l > scale_m else matrix_m

    size = len(chosen)
    total = size + 2 * quiet_modules
    scale = max_px // total
    if scale < 1:
        raise ValueError(
            f"QR code of {total} modules (including quiet zone) does not fit in {max_px} px."
        )

    small = Image.new("RGB", (total, total), light)
    pixels = small.load()
    assert pixels is not None
    for r, row in enumerate(chosen):
        y = r + quiet_modules
        for c, is_dark in enumerate(row):
            if is_dark:
                pixels[c + quiet_modules, y] = dark

    if scale == 1:
        return small
    return small.resize((total * scale, total * scale), Image.Resampling.NEAREST)


_WIFI_ESCAPE_CHARS = frozenset('\\;,:"')


def _escape_wifi_field(value: str) -> str:
    return "".join(f"\\{ch}" if ch in _WIFI_ESCAPE_CHARS else ch for ch in value)


def wifi_qr_payload(ssid: str, password: str = "") -> str:
    """Format a standard Wi-Fi network QR payload (``nopass`` or ``WPA``)."""
    escaped_ssid = _escape_wifi_field(ssid)
    if not password:
        return f"WIFI:S:{escaped_ssid};T:nopass;;"
    escaped_password = _escape_wifi_field(password)
    return f"WIFI:S:{escaped_ssid};T:WPA;P:{escaped_password};;"
