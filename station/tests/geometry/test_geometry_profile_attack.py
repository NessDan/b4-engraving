"""Attacks on laserstation.geometry.profile, written by someone who did not write it.

The point of view is a hostile or broken backend: a file that makes the station crash,
hang, run out of memory, or accept something docs/engraving-profile.md forbids. Every
test here states what the profile document or the module contract promises. A failing
test is a defect in the parser (or in what it lets through), not a test to loosen.

Budgets: anything over 5 seconds or 300 MB on the dev PC is a defect, because the target
is a Raspberry Pi with 1 GB of memory that is several times slower. Time is measured
without tracemalloc (which slows Python code down several times) and memory in a second,
separate run with tracemalloc.

Some expectations come from headless Chrome, because the admin page previews a design by
drawing the stored bytes as an SVG image (backend/public/admin/blank.js), and what the
owner approves must be what is engraved. Those were checked on 2026-11-15 with Chrome
157.0.8103.78 by reading getBBox() and getTotalLength() of test paths; each such test
says what Chrome did.
"""

from __future__ import annotations

import gc
import hashlib
import math
import random
import time
import tracemalloc

import pytest

from laserstation.errors import ArtworkError
from laserstation.geometry.profile import ProfileLimits, check_profile_svg, parse_profile_svg
from laserstation.geometry.region import Region

# ------------------------------------------------------------------------- helpers

DECLARATION = '<?xml version="1.0" encoding="UTF-8"?>\n'
NS = 'xmlns="http://www.w3.org/2000/svg"'
SIZE = 'width="80mm" height="61mm" viewBox="0 0 80 61"'
MARK = 'data-engraving-profile="1"'
ROOT = f"{NS} {SIZE} {MARK}"
SQUARE = "M20 20 L60 20 L60 40 L20 40 Z"
SQUARE_PATH = f'<path d="{SQUARE}"/>'

SECONDS_BUDGET = 5.0
BYTES_BUDGET = 300_000_000


def svg(body: str, root: str = ROOT, head: str = DECLARATION, tail: str = "\n") -> bytes:
    return f"{head}<svg {root}>{body}</svg>{tail}".encode("ascii")


def path(d: str, attributes: str = "") -> bytes:
    return svg(f'<path d="{d}"{attributes}/>')


def rejected(data: bytes, rule: int | None) -> str:
    """Parse and expect a refusal naming ``rule`` (None: the "nothing to engrave" one)."""
    with pytest.raises(ArtworkError) as caught:
        parse_profile_svg(data)
    message = str(caught.value)
    if rule is None:
        assert "rule" not in message
    else:
        assert message.endswith(f"(engraving profile rule {rule})."), message
    return message


def all_points(artwork):
    for filled in artwork.paths:
        for ring in filled.rings:
            yield from ring


def seconds_of(function, *arguments):
    """(result or exception, seconds), measured without tracemalloc."""
    gc.collect()
    start = time.perf_counter()
    try:
        outcome = function(*arguments)
    except ArtworkError as refusal:
        outcome = refusal
    return outcome, time.perf_counter() - start


def peak_bytes_of(function, *arguments) -> int:
    gc.collect()
    tracemalloc.start()
    try:
        function(*arguments)
    except ArtworkError:
        pass
    finally:
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
    return peak


def within_budget(data: bytes) -> ArtworkError | object:
    """Parse ``data`` once for time and once for memory; both must be in budget."""
    outcome, seconds = seconds_of(parse_profile_svg, data)
    assert seconds < SECONDS_BUDGET, f"{seconds:.2f} s for {len(data):,} bytes"
    peak = peak_bytes_of(parse_profile_svg, data)
    assert peak < BYTES_BUDGET, f"{peak / 1e6:.0f} MB for {len(data):,} bytes"
    return outcome


def filler_room(*parts: str) -> int:
    """How many bytes are left under the 1,000,000-byte limit around these parts."""
    return 1_000_000 - len(svg("".join(parts)))


# ==================================================== smuggling forbidden content


@pytest.mark.parametrize(
    ("data", "rule"),
    [
        # DOCTYPE and entities, in every place and spelling the reader might see them.
        (svg(SQUARE_PATH, head='<!DOCTYPE svg [<!ENTITY a "M20 20">]>\n'), 2),
        (svg(SQUARE_PATH, head=DECLARATION + "<!DOCTYPE svg>\n"), 2),
        (svg(SQUARE_PATH, head=DECLARATION + '<!DOCTYPE svg SYSTEM "file:///etc/x">'), 2),
        (svg(SQUARE_PATH, head="<!doctype svg>"), 1),
        (svg(SQUARE_PATH, head="<!DocType svg>"), 1),
        (svg("<!-- <!DOCTYPE svg> -->" + SQUARE_PATH), 2),
        (svg("<!-- <!ENTITY a 'b'> -->" + SQUARE_PATH), 2),
        (svg(SQUARE_PATH, tail="\n<!-- <!DOCTYPE svg> -->"), 2),
        (svg("<title>&nbsp;</title>" + SQUARE_PATH), 1),
        (svg("<title>&a;</title>" + SQUARE_PATH), 1),
        (path("M20 20 L60 20 &amp; L60 40 Z"), 8),
        # Processing instructions: only the XML declaration, and only at the very start.
        (svg(SQUARE_PATH, head='<?xml-stylesheet href="x.css"?>'), 2),
        (svg(SQUARE_PATH, head=DECLARATION + '<?xml-stylesheet href="x.css"?>'), 2),
        (svg("<title><?php x ?></title>" + SQUARE_PATH), 2),
        (svg(SQUARE_PATH, tail="<?x?>"), 2),
        (svg(SQUARE_PATH, head='<?XML version="1.0"?>'), 1),
        (svg(SQUARE_PATH, head=DECLARATION + DECLARATION), 1),
        (svg(SQUARE_PATH, head=" " + DECLARATION), 1),
        (svg(SQUARE_PATH, head="<!-- x -->" + DECLARATION), 1),
        (svg(SQUARE_PATH, head='<?xml version="1.1"?>'), 1),
        (svg(SQUARE_PATH, head='<?xml version="1.0" encoding="UTF-16"?>'), 1),
        (svg(SQUARE_PATH, head='<?xml version="1.0" encoding="ISO-8859-1"?>'), 1),
        (svg(SQUARE_PATH, head='<?xml version="1.0" encoding="UTF-7"?>'), 1),
        (svg(SQUARE_PATH, head='<?xml version="1.0" encoding="EBCDIC-US"?>'), 1),
        (svg(SQUARE_PATH, head='<?xml version="1.0" foo="bar"?>'), 1),
        (svg(SQUARE_PATH, head="<?xml?>"), 1),
        # CDATA could hide markup from one reader and not another.
        (svg("<title><![CDATA[x]]></title>" + SQUARE_PATH), 1),
        (svg("<![CDATA[ ]]>" + SQUARE_PATH), 1),
        # Namespaces: one plain SVG namespace on the root, nothing else anywhere.
        (
            b'<s:svg xmlns:s="http://www.w3.org/2000/svg" '
            + f'{SIZE} {MARK}><s:path d="{SQUARE}"/></s:svg>'.encode(),
            4,
        ),
        (svg(f'<s:path xmlns:s="http://www.w3.org/2000/svg" d="{SQUARE}"/>'), 6),
        (svg(f'<path xmlns="http://www.w3.org/2000/svg" d="{SQUARE}"/>'), 6),
        (svg(f'<path xmlns="http://example.com/evil" d="{SQUARE}"/>'), 5),
        (svg(f'<title xmlns="">t</title>{SQUARE_PATH}'), 5),
        (svg(SQUARE_PATH, root=f'{NS} xmlns:x="http://www.w3.org/1999/xlink" {SIZE} {MARK}'), 4),
        (
            svg(
                SQUARE_PATH,
                root=f'{NS} xmlns:xml="http://www.w3.org/XML/1998/namespace" ' + SIZE + " " + MARK,
            ),
            4,
        ),
        (svg(SQUARE_PATH, root=f'{NS} {SIZE} {MARK} xml:space="preserve"'), 4),
        (svg(SQUARE_PATH, root=f'{NS} {SIZE} {MARK} xml:base="http://example.com/"'), 4),
        (path(SQUARE, ' xml:base="http://example.com/"'), 6),
        (path(SQUARE, ' xml:space="preserve"'), 6),
        (svg(SQUARE_PATH, root=f"{SIZE} {MARK}"), 3),
        (svg(SQUARE_PATH, root=f'xmlns="http://www.w3.org/2000/svg/" {SIZE} {MARK}'), 3),
        (svg(SQUARE_PATH, root=f'xmlns="HTTP://www.w3.org/2000/svg" {SIZE} {MARK}'), 3),
        # Case: XML and SVG names are case-sensitive.
        (f"<SVG {ROOT}>{SQUARE_PATH}</SVG>".encode(), 3),
        (svg(f'<Path d="{SQUARE}"/>'), 5),
        (svg(f'<PATH d="{SQUARE}"/>'), 5),
        (svg(f'<path D="{SQUARE}"/>'), 6),
        (svg(f'<path d="{SQUARE}" Fill-Rule="evenodd"/>'), 6),
        (svg(f'<path d="{SQUARE}" fill-rule="EvenOdd"/>'), 6),
        (svg(SQUARE_PATH, root=f'{NS} width="80mm" height="61mm" viewbox="0 0 80 61" {MARK}'), 4),
        # Presentation sneaking onto a path.
        (path(SQUARE, ' style="fill:none"'), 6),
        (path(SQUARE, ' transform="scale(2)"'), 6),
        (path(SQUARE, ' fill="none"'), 6),
        (path(SQUARE, ' stroke="#000" stroke-width="40"'), 6),
        (path(SQUARE, ' class="x"'), 6),
        (path(SQUARE, ' clip-path="url(#a)"'), 6),
        (path(SQUARE, ' fill-rule="nonzero" fill-rule="evenodd"'), 1),
        (path(SQUARE, ' fill-rule=" evenodd"'), 6),
        (path(SQUARE, ' fill-rule="inherit"'), 6),
        # Other elements, nesting and text.
        (svg("<style>path{transform:scale(9)}</style>" + SQUARE_PATH), 5),
        (svg('<g transform="scale(9)">' + SQUARE_PATH + "</g>"), 5),
        (svg(f'<path d="{SQUARE}"><title>t</title></path>'), 5),
        (svg(f"<title>{SQUARE_PATH}</title>"), 5),
        (svg(f"<desc><desc>x</desc></desc>{SQUARE_PATH}"), 5),
        (svg(f"<svg {ROOT}>{SQUARE_PATH}</svg>"), 5),
        (svg('<use href="#a"/>' + SQUARE_PATH), 5),
        (svg('<image href="data:,"/>' + SQUARE_PATH), 5),
        (svg('<text x="20" y="20">HI</text>' + SQUARE_PATH), 5),
        (svg("<script>alert(1)</script>" + SQUARE_PATH), 5),
        (svg("M20 20 L60 20 L60 40 Z" + SQUARE_PATH), 5),
        (svg("&#xA0;" + SQUARE_PATH), 5),
        (svg(SQUARE_PATH + "<title>t</title>", tail="x"), 1),
        (svg(SQUARE_PATH, tail=f"<svg {ROOT}>{SQUARE_PATH}</svg>"), 1),
        # Comments are markup, not something path data can hold.
        (path("M20 20 <!-- --> L60 20 L60 40 Z"), 1),
        (svg(f'<path <!-- x --> d="{SQUARE}"/>'), 1),
        (svg("<!-- a -- b -->" + SQUARE_PATH), 1),
        # A non-ASCII space written as a character reference inside path data.
        (path("M20&#xA0;20 L60 20 L60 40 Z"), 9),
        (path("M20 20&#x2028;L60 20 L60 40 Z"), 8),
        (path("M20 20 L60 20 L60 40 &#xFF3A;"), 8),
        (path("M&#x661;0 20 L60 20 L60 40 Z"), 9),
    ],
)
def test_smuggled_content_is_refused_naming_the_right_rule(data, rule):
    rejected(data, rule)


@pytest.mark.parametrize(
    "encoded",
    [
        svg(SQUARE_PATH).decode().encode("utf-16"),
        svg(SQUARE_PATH).decode().encode("utf-16-le"),
        svg(SQUARE_PATH).decode().encode("utf-16-be"),
        svg(SQUARE_PATH).decode().encode("utf-32"),
        svg(SQUARE_PATH).decode().encode("utf-32-le"),
        b"\xef\xbb\xbf" + svg(SQUARE_PATH),
        b"\xef\xbb\xbf" + svg(SQUARE_PATH, head=""),
        svg(SQUARE_PATH, head="").decode().encode("cp500"),
        svg(SQUARE_PATH, head='<?xml version="1.0" encoding="UTF-7"?>')
        + b"+ADw-path d=+ACI-M2 9 L78 9 L78 52 Z+ACI-/+AD4-",
        svg(SQUARE_PATH) + b"\x00",
    ],
)
def test_other_encodings_and_byte_order_marks_are_refused_as_rule_1(encoded):
    rejected(encoded, 1)


@pytest.mark.parametrize("byte", [*range(0x00, 0x09), 0x0B, 0x0C, *range(0x0E, 0x20), 0x80, 0xFF])
def test_every_byte_that_is_not_plain_ascii_text_is_refused_anywhere(byte):
    for place in ("<title>@</title>", "<!-- @ -->", '<path id="@" d="M2 9"/>'):
        data = svg(place + SQUARE_PATH).replace(b"@", bytes([byte]))
        rejected(data, 1)


def test_title_desc_and_comments_are_ignored_and_change_nothing():
    """Rule 2 and rule 5: comments anywhere, any number of title and desc, are ignored."""
    plain = parse_profile_svg(svg(SQUARE_PATH))
    noisy = svg(
        "<!-- a --><title>x &lt;path d=&quot;M2 9 L78 52&quot;/&gt;</title>"
        "<desc>y</desc><title/><!-- <path d='M2 9'/> -->"
        + SQUARE_PATH
        + "<desc>z<!-- c --></desc>",
        tail="<!-- after -->\n",
    )
    assert parse_profile_svg(noisy).paths == plain.paths


def test_a_character_reference_is_read_as_the_character_as_a_browser_would():
    """&#x4D; is an M to every XML reader, Chrome's included; it is not smuggling."""
    artwork = parse_profile_svg(path("&#x4D;20 20 L60 20&#10;L60 40&#9;Z"))
    assert artwork.paths[0].rings == (((20.0, 20.0), (60.0, 20.0), (60.0, 40.0)),)


def test_an_id_is_ignored_whatever_it_holds():
    data = path(SQUARE, ' id="x&quot; style=&quot;fill:none;transform:scale(9)"')
    assert parse_profile_svg(data).paths == parse_profile_svg(path(SQUARE)).paths


# ============================================================ numeric attacks


@pytest.mark.parametrize(
    "d",
    [
        "M1e400 20 L60 20 L60 40 Z",
        "M-1e400 20 L60 20 L60 40 Z",
        "M20 20 L60 20 L60 1e309 Z",
        "M20 20 L60 20 L60 40 L" + "9" * 400 + " 40 Z",
        "M20 20 L60 20 L60 40 L" + "9" * 900_000 + " 40 Z",
        "M20 20 L1e308 20 L1e308 40 L60 40 Z",
        "M20 20 L1.7e308 20 L60 40 Z",
        "M20 20 C1e308 20 -1e308 40 60 40 S1e308 40 60 50 Z",
    ],
    ids=lambda d: d if len(d) < 60 else f"{d[:30]}...({len(d):,} characters)",
)
def test_numbers_that_are_or_become_infinite_are_refused_never_crash(d):
    """Changed on 2026-11-16: two of these added relative steps of 1e308 and 1.7e308 until
    they overflowed. Relative commands are refused under rule 8 now (see
    RELATIVE_ATTACKS below), so nothing adds up; they are written here as absolute points."""
    with pytest.raises(ArtworkError, match=r"engraving profile rule (9|11)\)\.$"):
        parse_profile_svg(path(d))


@pytest.mark.parametrize(
    "d",
    [
        "M20 20 L60 20 Q1e300 1e300 60 40 Z",
        "M20 20 L60 20 C1e154 1e154 -1e154 -1e154 60 40 Z",
        "M20 20 L60 20 C40 -1e7 40 1e7 60 40 Z",
        "M20 20 L60 20 Q40 40.0000001e9 60 40 Z",
    ],
)
def test_gigantic_control_points_with_endpoints_inside_are_refused_quickly(d):
    """Changed on 2026-11-16: "M20 20 l1.7e308 0 l-1.7e308 0 L60 40 Z" was here, refused
    under rule 9 or 11. Its relative steps are refused under rule 8 now (RELATIVE_ATTACKS)."""
    outcome, seconds = seconds_of(parse_profile_svg, path(d))
    assert isinstance(outcome, ArtworkError)
    assert str(outcome).endswith(("rule 9).", "rule 11)."))
    assert seconds < 1.0


def test_tiny_exponents_are_refused():
    """Changed on 2026-11-16. This test accepted h1e-400 as 0, because Chrome draws past it.
    Rule 9 now allows only exponents from -12 to 12, so that every reader reads a number the
    same way, and 1e-400 is refused like any other number outside that form.

    Changed again on 2026-11-16: rule 8 refuses the relative h before its number is read,
    so the number stands after an absolute H here."""
    rejected(path("M20 20 L60 20 L60 40 H1e-400 L20 40 Z"), 9)
    rejected(path("M20 20 L60 20 L60 40 h1e-400 L20 40 Z"), 8)


def test_a_very_long_fraction_is_refused_quickly():
    """Changed on 2026-11-16. This test read 900,002 digits after the decimal point as 30.
    Rule 9 now allows at most 12 digits after the point. The original point stands: quickly."""
    d = "M20 20 L60 20 L60 40 L30." + "0" * 900_000 + "1 40 Z"
    outcome, seconds = seconds_of(parse_profile_svg, path(d))
    assert seconds < 1.0
    assert isinstance(outcome, ArtworkError)
    assert str(outcome).endswith("(engraving profile rule 9).")


def test_a_long_run_of_leading_zeros_is_refused_quickly():
    """Corrected by the fixer. This test expected 900,000 leading zeros to be read as one
    ordinary number, 20. That contradicts what this file found in Chrome (CHROME_STOPS_AT
    below): Chrome reads at most 39 digits before the decimal point, leading zeros
    included, so the preview would stop drawing at this number while the station engraved
    the path. It is refused under rule 9 now. The original point stands: quickly."""
    d = "M" + "0" * 900_000 + "20 20 L60 20 L60 40 Z"
    outcome, seconds = seconds_of(parse_profile_svg, path(d))
    assert seconds < 1.0
    assert isinstance(outcome, ArtworkError)
    assert str(outcome).endswith("(engraving profile rule 9).")


@pytest.mark.parametrize(
    "number",
    [
        "nan",
        "NaN",
        "inf",
        "Infinity",
        "-inf",
        "0x14",
        "1_0",
        "20.",
        ".",
        "+",
        "-",
        "1e",
        "1e+",
        "1.e5",
        "--1",
        "+-1",
        "1d1",
        "&#x661;&#x660;",
        "&#xFF12;0",
    ],
)
def test_numbers_python_would_read_but_svg_does_not_are_refused(number):
    with pytest.raises(ArtworkError, match=r"engraving profile rule (8|9)\)\.$"):
        parse_profile_svg(path(f"M20 20 L60 20 L{number} 40 L60 40 Z"))


# Chrome stops drawing a path at a number it cannot read and draws nothing after it. It
# could not read these, all of which Python reads as ordinary values inside the window
# (checked 2026-11-15, Chrome 157, by getBBox and getTotalLength):
#   - an exponent above 38 ("0e39", "0e+39", "0E039", "0e99999"), whatever the mantissa
#     ("0.<41 zeros>3e42" is 3 to Python; "0e38" and "0e-99999" are fine in Chrome);
#   - more than 39 digits before the decimal point, leading zeros included
#     (40 zeros then "3", or 38 zeros then "30"; 39 digits are fine in Chrome).
# The admin page previews a design by letting the browser draw the stored bytes, so the
# owner would approve a picture missing everything after such a number, and the station
# would engrave all of it. The rule 9 sentence "standard SVG number syntax" is what both
# readers claim to follow; where they part, the station must refuse, as it already does
# for "20." for the same reason.
#
# Added on 2026-11-16 (the bypass the confirmer found): Chrome also stops at a number whose
# digits before the exponent are larger than the largest single-precision float, about
# 3.4e38, even when the exponent brings the value back: 5 and 38 zeros then e-37 is 50 to
# Python, and Chrome draws nothing after it. Rule 9 now allows at most 7 digits before the
# point and an exponent from -12 to 12, which closes all of these at once.
#
# Changed on 2026-11-16 (second time): five of these stood after a relative h, which rule 8
# refuses now before the number is read. They stand after an absolute H instead, so each is
# still refused for the number itself.
CHROME_STOPS_AT = [
    "H0e39",
    "H0e+39",
    "H0E039",
    "H0e99999",
    "H" + "0" * 40,
    "L" + "0" * 38 + "30 40",
    "L0." + "0" * 41 + "3e42 40",
    "L5" + "0" * 38 + "e-37 40",
    "L4" + "0" * 38 + "e-37 40",
    "H9" + "0" * 38 + "e-38",
]


@pytest.mark.parametrize("number", CHROME_STOPS_AT)
def test_numbers_a_browser_cannot_read_are_refused(number):
    """Defect: accepted, so the preview shows less than the station engraves."""
    rejected(path(f"M20 20 L60 20 L60 40 {number} L20 40 Z"), 9)


def test_a_whole_shape_hidden_from_the_preview_is_not_engraved():
    """The attack in one file: the browser draws the small square only.

    Chrome draws nothing of the second path, because its first number after the move is
    "0e39". The station must not engrave a 56 x 33 mm block the owner never saw.

    Changed on 2026-11-16: the number stood after a relative h, which rule 8 refuses now
    before the number is read; it stands after an absolute H, so rule 9 is what refuses it.
    """
    data = svg(
        '<path d="M30 30 L32 30 L32 32 L30 32 Z"/><path d="M10 15 H0e39 L66 15 L66 48 L10 48 Z"/>'
    )
    rejected(data, 9)


def test_the_bypass_with_a_negative_exponent_hides_nothing():
    """The confirmer's file: the station read it as a 40 x 33 mm rectangle, and Chrome drew
    none of it (getTotalLength 0). It must be refused."""
    rejected(path("M10 15 L5" + "0" * 38 + "e-37 15 L50 48 L10 48 Z"), 9)


def test_numbers_chrome_reads_are_still_accepted():
    """The boundary of rule 9 as it is now: the longest forms it accepts. Chrome 157 drew past
    every one of these with the value Python reads (checked 2026-11-16 with getBBox, by
    placing each number as a coordinate between two known points).

    Changed on 2026-11-16. This test used to accept h0e38, h0e-39, h0e-99999, 39 zeros and
    37 leading zeros. Chrome reads those too, but rule 9 is now narrower on purpose: at most
    7 digits before the point, 12 after it, and an exponent from -12 to 12.

    Changed again on 2026-11-16: the numbers were relative steps of 0 after h, and rule 8
    refuses relative commands now. The same forms are written as absolute H to x 20, and
    the two that only a value near 0 can have (a minus sign with 12 decimals and e-12, and
    the exponent -012) are read on their own, with a window around 0.

    Changed a third time on 2026-11-16: rule 9 puts every number on a 0.001 mm grid now, an
    optional minus sign, at most 3 digits before the point and 3 after it, with no plus
    sign and no exponent. A browser keeps about seven significant digits, so two numbers
    finer than that could be one number to it. The forms this test accepted until then are
    refused under rule 9, and the longest forms rule 9 accepts take their place. Chrome 157
    read every value from -999.999 to 999.999 in order, none two alike, and every spelling
    of a value with leading or trailing zeros as its plain form (checked 2026-11-16)."""
    d = (
        "M20 20 H0000000.000000000020e12 H+0.00000000002e+0012 H.000000000020e012"
        " H0.00000000002e" + "0" * 40 + "12 L60 20 L60 40 L0000030.000000000000 40"
        " L.300000000000e+2 40 L20 20 Z"
    )
    rejected(path(d), 9)
    rejected(path("M-0.000000000000e-12 0 L0e-012 1 L1 1 Z"), 9)
    d = "M020.000 020.000 H020 H20.0 H20.00 L060.000 020 L060 040.000 L030.000 040 L20 20 Z"
    artwork = parse_profile_svg(path(d))
    assert artwork.paths[0].rings == (((20.0, 20.0), (60.0, 20.0), (60.0, 40.0), (30.0, 40.0)),)
    near_zero = ProfileLimits(engrave_window_mm=(-1.0, -1.0, 1.0, 1.0))
    artwork = parse_profile_svg(path("M-000.000 0 L0.000 1 L1 1 Z"), near_zero)
    assert artwork.paths[0].rings == (((0.0, 0.0), (0.0, 1.0), (1.0, 1.0)),)


def test_relative_steps_are_refused_before_they_add_up():
    """Changed on 2026-11-16. This test said: each relative step is inside, the sum is not,
    so the file is refused at the point that leaves (x 79, rule 11). Relative commands are
    refused under rule 8 now, whatever they add up to; the same walk written with absolute
    points is still refused at the point that leaves."""
    rejected(path("M70 20" + " l1 0" * 9 + " L70 30 Z"), 8)
    absolute = "M70 20" + "".join(f" L{x} 20" for x in range(71, 80)) + " L70 30 Z"
    message = rejected(path(absolute), 11)
    assert "x 79" in message


def test_a_window_edge_reached_exactly_is_inside():
    artwork = parse_profile_svg(path("M2 9 L78 9 L78 52 L2 52 Z"))
    assert set(all_points(artwork)) == {(2.0, 9.0), (78.0, 9.0), (78.0, 52.0), (2.0, 52.0)}


@pytest.mark.parametrize(
    "d",
    [
        # Changed on 2026-11-16 (third time) from 1.9999999, 8.9999999, 78.0000001 and
        # 52.0000001, which rule 9 refuses first now: they are finer than its 0.001 mm grid
        # (the test after this one). These are the nearest numbers past the edges on the grid.
        "M1.999 9 L78 9 L78 52 Z",
        "M2 8.999 L78 9 L78 52 Z",
        "M2 9 L78.001 9 L78 52 Z",
        "M2 9 L78 9 L78 52.001 Z",
        "M40 30 L50 30 L50 40 Z M1 1",
        "M40 30 L50 30 L50 40 Z M40 30 L40 60",
        "M2 9 L78 9 Q90 30 78 52 Z",
        "M2 30 L40 10 Q45 7.5 50 10 Z",
    ],
)
def test_anything_outside_the_window_is_refused_even_a_lone_move(d):
    rejected(path(d), 11)


@pytest.mark.parametrize(
    "d",
    [
        "M1.9999999 9 L78 9 L78 52 Z",
        "M2 8.9999999 L78 9 L78 52 Z",
        "M2 9 L78.0000001 9 L78 52 Z",
        "M2 9 L78 9 L78 52.0000001 Z",
    ],
)
def test_points_a_ten_thousandth_past_the_window_are_finer_than_the_grid(d):
    # Refused under rule 11 in the test above until 2026-11-16; rule 9 refuses them first now.
    rejected(path(d), 9)


def test_a_curve_whose_control_point_is_outside_but_whose_curve_is_inside_is_accepted():
    """Rule 11 is about the flattened curve, not its control points."""
    artwork = parse_profile_svg(path("M30 10 Q40 8.5 50 10 L50 20 L30 20 Z"))
    assert min(y for _, y in all_points(artwork)) >= 9.0


# ========================================================== structural attacks


def test_one_megabyte_of_the_shortest_commands_is_refused_within_budget():
    """The densest command count: 'H2', two bytes each, about 500,000 in one path.
    (Changed on 2026-11-16 from 'h0', which rule 8 refuses now.)"""
    count = (filler_room('<path d="M2 9"/>') - 2) // 2
    data = path("M2 9" + "H2" * count)
    assert len(data) <= 1_000_000
    outcome = within_budget(data)
    assert isinstance(outcome, ArtworkError)
    assert str(outcome).endswith("(engraving profile rule 7).")


def test_one_megabyte_of_repeated_arguments_is_refused_within_budget():
    # Changed on 2026-11-16 from "h" and " 0": rule 8 refuses relative commands now.
    count = (filler_room('<path d="M2 9H"/>') - 2) // 2
    data = path("M2 9H" + " 2" * count)
    outcome = within_budget(data)
    assert isinstance(outcome, ArtworkError)
    assert str(outcome).endswith("(engraving profile rule 7).")


def test_exactly_200000_commands_are_accepted_and_one_more_is_refused():
    """Rule 7. Every command counts, repeated arguments and Z included."""
    # M (1) + 99,998 x "H3 2" (199,996) + V10 + H3 + Z = 200,000 commands. (Changed on
    # 2026-11-16 from "h1-1" and "v1h1Z", which rule 8 refuses now.)
    exact = "M2 9" + "H3 2" * 99_998 + "V10H3Z"
    artwork = within_budget(path(exact))
    assert not isinstance(artwork, ArtworkError), artwork
    rejected(path(exact.replace("V10H3Z", "V10H3H3Z")), 7)


def test_commands_are_counted_across_paths():
    # Changed on 2026-11-16 from " h1 -1" and " v1 Z": rule 8 refuses relative commands now.
    half = "M2 9" + " H3 2" * 49_999 + " V10 Z"  # 100,001 commands
    rejected(svg(f'<path d="{half}"/><path d="{half}"/>'), 7)


def test_2000_paths_are_accepted_and_2001_are_refused():
    triangle = '<path d="M2 9 L3 9 L3 10 Z"/>'
    assert len(parse_profile_svg(svg(triangle * 2000)).paths) == 2000
    rejected(svg(triangle * 2001), 7)


def test_one_megabyte_of_paths_is_refused_within_budget():
    tiny = '<path d="M2 9"/>'
    data = svg(tiny * (filler_room() // len(tiny)))
    outcome = within_budget(data)
    assert str(outcome).endswith("(engraving profile rule 7).")


def test_exactly_one_million_bytes_is_accepted_and_one_more_is_refused():
    padding = filler_room(SQUARE_PATH, "<!---->")
    exact = svg(SQUARE_PATH + "<!--" + " " * padding + "-->")
    assert len(exact) == 1_000_000
    parse_profile_svg(exact)
    over = svg(SQUARE_PATH + "<!--" + " " * (padding + 1) + "-->")
    rejected(over, 1)
    _, seconds = seconds_of(parse_profile_svg, b"<" * 50_000_000)
    assert seconds < 0.5


def test_a_megabyte_of_white_space_inside_path_data_is_fine():
    gap = " " * (filler_room(SQUARE_PATH) - 10)
    data = path("M20 20" + gap + "L60 20 L60 40 Z")
    artwork = within_budget(data)
    assert artwork.paths[0].rings == (((20.0, 20.0), (60.0, 20.0), (60.0, 40.0)),)


def test_a_megabyte_of_white_space_between_elements_is_fine():
    data = svg("\n" * (filler_room(SQUARE_PATH) - 1) + SQUARE_PATH)
    within_budget(data)


def test_deeply_nested_elements_are_refused_within_budget():
    depth = filler_room() // 9
    data = svg("<title>" + "<a>" * depth + "</a>" * depth + "</title>" + SQUARE_PATH)
    outcome = within_budget(data)
    assert str(outcome).endswith("(engraving profile rule 5).")


def test_a_megabyte_of_empty_elements_is_refused_within_budget():
    data = svg("<a/>" * (filler_room() // 4))
    outcome = within_budget(data)
    assert str(outcome).endswith("(engraving profile rule 5).")


def test_a_megabyte_of_title_attributes_does_not_hurt():
    names = " ".join(f"a{i}=''" for i in range(filler_room("<title/>", SQUARE_PATH) // 12))
    within_budget(svg(f"<title {names}/>" + SQUARE_PATH))


def test_tens_of_thousands_of_subpaths_in_one_path_are_read_within_budget():
    triangles = "M2 9L3 9 3 10Z" * 49_000  # 196,000 commands, 49,000 rings
    artwork = within_budget(path(triangles))
    assert len(artwork.paths[0].rings) == 49_000


BACK_AND_FORTH = "C78 52 2 9 78 52 C2 9 78 52 2 9"
"""Two curves running corner to corner and back, each about 115 points once flattened."""


@pytest.mark.slow
def test_the_point_limit_holds_and_the_worst_accepted_file_is_within_budget():
    """About 135 KB of curves, just under 1,000,000 points: the most work the parser
    accepts. One more batch of curves goes over the limit and is refused (rule 7)."""
    accepted = path("M2 9" + BACK_AND_FORTH * 4347 + "L2 9.5Z")
    artwork = within_budget(accepted)
    assert not isinstance(artwork, ArtworkError), artwork
    assert 990_000 < sum(1 for _ in all_points(artwork)) <= 1_000_000
    refused = path("M2 9" + BACK_AND_FORTH * 4400 + "L2 9.5Z")
    outcome = within_budget(refused)
    assert str(outcome).endswith("(engraving profile rule 7).")


@pytest.mark.slow
def test_a_small_accepted_file_can_be_turned_into_a_region_in_time():
    """Defect: the parser accepts it, then planning it takes far over the budget.

    A 7.9 KB file, one ring running corner to corner and back 250 times (about 57,000
    points). Region.from_artwork took 16 to 17 s for it on the dev PC (4.9 s for 160
    times, a 5 KB file), the parser itself under 0.1 s. The time grows with the
    square of the length; the parser accepts 4,347 times (see the test above), which would
    take hours. Whatever the parser lets through must be plannable within the budget,
    or the planner must bound the work itself.
    """
    artwork = parse_profile_svg(path("M2 9" + BACK_AND_FORTH * 250 + "L2 9.5Z"))
    _, seconds = seconds_of(Region.from_artwork, artwork)
    assert seconds < SECONDS_BUDGET, f"Region.from_artwork took {seconds:.1f} s"


# =============================================== conformance, rule by rule


def test_the_documents_example_is_accepted():
    # Changed on 2026-11-16: the second curve was "S48 30 50 28". Profile version 1 has no
    # smooth curves, and the document's example writes the same curve as C now. The old
    # example is refused under rule 8.
    example = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<svg xmlns="http://www.w3.org/2000/svg" width="80mm" height="61mm" '
        b'viewBox="0 0 80 61" data-engraving-profile="1">\n'
        b"  <title>NESSDAN</title>\n"
        b'  <path d="M20 20 L60 20 L60 40 L20 40 Z M25 25 L25 35 L55 35 L55 25 Z" '
        b'fill-rule="evenodd"/>\n'
        b'  <path d="M30 28 C32 26 38 26 40 28 C42 30 48 30 50 28 L50 32 L30 32 Z"/>\n'
        b"</svg>\n"
    )
    artwork = parse_profile_svg(example)
    assert [p.fill_rule for p in artwork.paths] == ["evenodd", "nonzero"]
    assert check_profile_svg(example) is None
    rejected(example.replace(b"C42 30 48 30 50 28", b"S48 30 50 28"), 8)


@pytest.mark.parametrize(
    "head",
    [
        "",
        '<?xml version="1.0"?>',
        "<?xml version='1.0' encoding='utf-8'?>",
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n\n',
        '<?xml version = "1.0" ?>',
        DECLARATION + "<!-- before the root -->\n",
    ],
)
def test_rule_1_and_2_allow_these_starts(head):
    parse_profile_svg(svg(SQUARE_PATH, head=head))


@pytest.mark.parametrize(
    "size",
    [
        'width="80.0mm" height="61.0mm" viewBox="0 0 80 61"',
        'width="80.000mm" height="61mm" viewBox="0.0 0.0 80.0 61.000"',
        'height="61mm" viewBox="0 0 80 61" width="80mm"',
    ],
)
def test_rule_4_allows_decimals_and_any_attribute_order(size):
    parse_profile_svg(svg(SQUARE_PATH, root=f"{NS} {size} {MARK}"))


@pytest.mark.parametrize(
    "root",
    [
        f"{NS} {SIZE}",
        f'{NS} width="80mm" height="61mm" {MARK}',
        f'{NS} width="80mm" viewBox="0 0 80 61" {MARK}',
        f'{NS} height="61mm" viewBox="0 0 80 61" {MARK}',
        f'{NS} {SIZE} data-engraving-profile="2"',
        f'{NS} {SIZE} data-engraving-profile="01"',
        f'{NS} {SIZE} data-engraving-profile=" 1"',
        f'{NS} width="81mm" height="61mm" viewBox="0 0 80 61" {MARK}',
        f'{NS} width="80mm" height="62mm" viewBox="0 0 80 61" {MARK}',
        f'{NS} width="80mm" height="61mm" viewBox="-0.5 0 80 61" {MARK}',
        f'{NS} width="80mm" height="61mm" viewBox="0 0 160 122" {MARK}',
        f'{NS} width="80" height="61" viewBox="0 0 80 61" {MARK}',
        f'{NS} width="8e1mm" height="61mm" viewBox="0 0 80 61" {MARK}',
        f'{NS} width="80 mm" height="61mm" viewBox="0 0 80 61" {MARK}',
        f'{NS} width="80MM" height="61mm" viewBox="0 0 80 61" {MARK}',
        f'{NS} width="80mm" height="61mm" viewBox="0 0 80 61" {MARK} preserveAspectRatio="none"',
        f'{NS} width="80mm" height="61mm" viewBox="0 0 80 61" {MARK} transform="scale(2)"',
        f'{NS} width="80mm" height="61mm" viewBox="0 0 80 61" {MARK} style="overflow:visible"',
        f'{NS} width="80mm" height="61mm" viewBox="0 0 80 61" {MARK} x="10"',
    ],
)
def test_rule_4_refuses_anything_but_the_four_attributes_with_their_values(root):
    rejected(svg(SQUARE_PATH, root=root), 4)


def test_rule_5_needs_at_least_one_path():
    rejected(svg("<title>t</title><desc>d</desc>"), 5)
    rejected(svg(""), 5)


def test_rule_6_needs_d_and_allows_only_two_fill_rules():
    rejected(svg('<path fill-rule="evenodd"/>'), 6)
    parse_profile_svg(path(SQUARE, ' fill-rule="nonzero" id="a"'))
    parse_profile_svg(path(SQUARE, ' id="" fill-rule="evenodd"'))


@pytest.mark.parametrize(
    "d",
    [
        "M20 20 L60 20 L60 40 Z",
        "M20 20 L60 20 L60 40 z",
        "M20 20 H60 V40 Z",
        "M20 20 C30 10 50 10 60 20 L60 40 Z",
        # Changed on 2026-11-16: the S and T forms of these two are refused now
        # (SMOOTH_ATTACKS below); here they are written out as C and Q.
        "M20 20 C30 10 35 10 40 20 C45 30 50 30 60 20 L60 40 Z",
        "M20 20 Q40 10 60 20 L60 40 Z",
        "M20 20 Q30 10 40 20 Q50 30 60 20 L60 40 Z",
        "M20,20,60,20,60,40z",
        "M20 20L60 20L60 40Z",
        "M20 20 60 20 60 40",
        "M60 30L20 30 60 20z",
        # Changed on 2026-11-16 (third time) from "M+20 +20 L+6e1 2e1 L60.0 4.0e1 Z": rule 9
        # has no plus sign and no exponent now (the test after this one). Its twin:
        "M20 20 L60 20 L60.0 40.0 Z",
        "M20 20 L60 20 L60 40",
    ],
)
def test_rule_8_every_allowed_command_is_accepted(d):
    """Changed on 2026-11-16: eight relative paths were accepted here. Rule 8 allows
    absolute commands only now, and they are refused in RELATIVE_ATTACKS below. Each had an
    absolute twin here already, except "M60 30l-40 0 40-10z", whose twin was added."""
    artwork = parse_profile_svg(path(d))
    assert artwork.paths


def test_signs_and_exponents_that_were_accepted_are_refused_under_rule_9():
    # Accepted by the test above until 2026-11-16 (third change to rule 9 that day).
    rejected(path("M+20 +20 L+6e1 2e1 L60.0 4.0e1 Z"), 9)


TINY_STEPS = " 38e-7" * 300
"""300 relative steps of 0.0000038 mm. Near x = 70 that is under half the step Chrome's
single-precision numbers can take, so Chrome drops every one; the station adds them all."""

RELATIVE_ATTACKS = [
    # The two attack files found on 2026-11-16, with 300 steps instead of 150,000. With
    # 150,000 (900,187 bytes) the station, the backend and the admin page all accepted them.
    # The first: the station burns a triangle 0.57 mm wide and 20 mm tall, Chrome draws
    # nothing. The second: the station burns the square at x 70.57, Chrome draws it at x 70.
    f"M70 20 h{TINY_STEPS} v20 z",
    f"M70 20 h{TINY_STEPS} m0 5 h5 v5 h-5 z",
    # Relative curves add up the same way (60,000 of these put the station at x 70.228 and
    # Chrome at x 70).
    "M70 20" + " q19e-7 0 38e-7 0" * 300 + " v20 z",
    # Steps that cancel exactly in doubles end somewhere else in Chrome.
    "M60 20 l" + " 0.3333333 0 -0.3333333 0" * 300 + " v20 h5 z",
    # Accepted by test_rule_8_every_allowed_command_is_accepted until 2026-11-16.
    "m20 20 l40 0 l0 20 z",
    "M20 20 h40 v20 z",
    "M20 20 c10 -10 30 -10 40 0 l0 20 z",
    "M20 20 c10 -10 15 -10 20 0 s10 10 20 0 l0 20 z",
    "M20 20 q20 -10 40 0 l0 20 z",
    "M20 20 q10 -10 20 0 t20 0 l0 20 z",
    "m20 20 40 0 0 20z",
    "M60 30l-40 0 40-10z",
    # Refused under rule 9 or 11 by the numeric attacks above until 2026-11-16.
    "M20 20 l1e308 0 l1e308 0 L60 40 Z",
    "M20 20 l1.7e308 0 l1.7e308 0 Z",
    "M20 20 l1.7e308 0 l-1.7e308 0 L60 40 Z",
]


@pytest.mark.parametrize(
    "d", RELATIVE_ATTACKS, ids=lambda d: d if len(d) < 60 else f"{d[:30]}...({len(d):,} chars)"
)
def test_rule_8_relative_commands_are_refused(d):
    """Decided on 2026-11-16: profile version 1 allows absolute commands only. Chrome turns
    relative steps into coordinates in single precision and the station in double, so a
    file of many tiny steps is drawn in one place in the preview and burned in another.

    Changed on 2026-11-16: s and t are refused as smooth curves too since smooth curves left
    the profile, and the sentence for them says "relative smooth curve command". The first
    relative letter in the path is the one refused."""
    message = rejected(path(d), 8)
    first = next(letter for letter in d if letter in "mlhvcsqt")
    expected = "relative smooth curve command" if first in "st" else "relative command"
    assert f"{expected} {first};" in message


def t_chain(steps: int) -> str:
    """The T chain found on 2026-11-16, with ``steps`` T commands between its first curve and
    its last. Every T mirrors the control point the T before it mirrored. Chrome reads
    69.9999962 and 70.0000038 both as 70 in single precision and the station does not, so
    the station's mirrored point drifts 7.6e-6 mm a step and Chrome's stays put."""
    chain = " ".join("T70.0000038 20" if k % 2 else "T69.9999962 20" for k in range(1, steps + 1))
    return f"M70 20 Q70 25 69.9999962 20 {chain} T76 20 z"


def t_chain_on_the_grid(steps: int) -> str:
    """The T chain with its end points on rule 9's 0.001 mm grid, 69.999 and 70.001: the
    nearest grid points that keep it alternating. Added on 2026-11-16 (third time), when the
    chain as found became a rule 9 refusal (its first curve ends at 69.9999962, before any
    T), so that rule 8's refusal of T is still shown on the same attack."""
    chain = " ".join("T70.001 20" if k % 2 else "T69.999 20" for k in range(1, steps + 1))
    return f"M70 20 Q70 25 69.999 20 {chain} T76 20 z"


S_CHAIN = (
    "M70 20 C70 25 70 25 69.9999962 20"
    + " S70 15 70.0000038 20 S70 25 69.9999962 20" * 150
    + " S76 15 76 20 z"
)
"""The same chain with S: each S gives its second control point itself, so S does not add
up the way T does, but its first control point is still borrowed."""

SMOOTH_ATTACKS = [
    # Accepted by test_rule_8_every_allowed_command_is_accepted until 2026-11-16.
    "M20 20 C30 10 35 10 40 20 S50 30 60 20 L60 40 Z",
    "M20 20 Q30 10 40 20 T60 20 L60 40 Z",
    # The T chain, here with 300 steps. With 60,000 (900,210 bytes) all three checkers
    # accepted it, and Chrome's box and the station's ended 0.228 mm apart. Changed on
    # 2026-11-16 (third time) from t_chain(300) and S_CHAIN, which rule 9 refuses first now
    # (test_the_chains_as_found_are_refused_for_numbers_finer_than_the_grid below); here
    # their end points are on the grid, so the S and the T are what is refused.
    t_chain_on_the_grid(300),
    S_CHAIN.replace("69.9999962", "69.999").replace("70.0000038", "70.001"),
]


@pytest.mark.parametrize("d", [t_chain(300), S_CHAIN], ids=["t-chain", "s-chain"])
def test_the_chains_as_found_are_refused_for_numbers_finer_than_the_grid(d):
    """Refused under rule 8 until 2026-11-16 (test_rule_8_smooth_curves_are_refused). Their
    first curve ends at 69.9999962, finer than rule 9's 0.001 mm grid, and that number is
    read before the first S or T."""
    message = rejected(path(d), 9)
    assert "more than 3 digits after the decimal point" in message


@pytest.mark.parametrize(
    "d", SMOOTH_ATTACKS, ids=lambda d: d if len(d) < 60 else f"{d[:30]}...({len(d):,} chars)"
)
def test_rule_8_smooth_curves_are_refused(d):
    """Decided on 2026-11-16: profile version 1 has no smooth curves. Each S or T takes its
    first control point from the curve before it, so a long chain builds on every step's
    rounding, and a browser's rounding is not the station's."""
    message = rejected(path(d), 8)
    assert "smooth curve command" in message


def test_rule_8_refuses_the_full_size_t_chain_quickly():
    # Changed on 2026-11-16 (third time): the chain as found is refused under rule 9 now, at
    # its first curve's end point (69.9999962), before any T. On the grid it is refused under
    # rule 8, at the first T. Both quickly.
    data = path(t_chain(60_000))
    assert len(data) > 900_000

    _, seconds = seconds_of(rejected, data, 9)
    assert seconds < SECONDS_BUDGET

    data = path(t_chain_on_the_grid(60_000))
    _, seconds = seconds_of(rejected, data, 8)
    assert seconds < SECONDS_BUDGET


@pytest.mark.parametrize("letter", ["A", "a"])
def test_rule_8_arcs_are_refused(letter):
    rejected(path(f"M20 20 {letter}10 10 0 0 1 60 20 L60 40 Z"), 8)


@pytest.mark.parametrize("letter", list("BbDdEeFfGgIiJjKkNnOoPpRrUuWwXxYy"))
def test_rule_8_letters_that_are_no_command_are_refused(letter):
    with pytest.raises(ArtworkError, match=r"engraving profile rule (8|9)\)\.$"):
        parse_profile_svg(path(f"M20 20 L60 20 {letter}60 40 Z"))


@pytest.mark.parametrize(
    "d",
    ["L20 20 L60 20 L60 40 Z", "Z M20 20 L60 20 L60 40 Z", "C20 20 60 20 60 40", "20 20"],
)
def test_rule_10_a_path_must_start_with_a_move(d):
    with pytest.raises(ArtworkError, match=r"engraving profile rule (8|10)\)\.$"):
        parse_profile_svg(path(d))


def test_rule_10_an_unclosed_subpath_is_the_same_as_a_closed_one():
    closed = parse_profile_svg(path("M20 20 L60 20 L60 40 Z M30 30 L35 30 L35 35 Z"))
    open_ = parse_profile_svg(path("M20 20 L60 20 L60 40 M30 30 L35 30 L35 35"))
    assert closed.paths == open_.paths


def test_a_file_whose_paths_enclose_nothing_is_refused_as_nothing_to_engrave():
    rejected(svg('<path d="M20 20 L60 20 L40 20 Z"/><path d=""/><path d="M30 30"/>'), None)


def test_the_hash_is_of_the_bytes_exactly_as_given():
    data = svg(SQUARE_PATH, tail="\r\n<!-- x -->")
    assert parse_profile_svg(data).sha256 == hashlib.sha256(data).hexdigest()


# ==================================================================== messages

HUGE_NAME = "a" * 900_000

MESSAGE_CASES = [
    svg(f"<{HUGE_NAME}/>" + SQUARE_PATH),
    svg(f"<title {HUGE_NAME}='x'/>" + SQUARE_PATH.replace("<path", f"<path {HUGE_NAME}=''")),
    svg(SQUARE_PATH, root=f"{ROOT} {HUGE_NAME}=''"),
    path("M20 20 L" + "9" * 900_000 + " 40 Z"),
    path("M20 20 L60 20 " + "x" * 900_000),
    path("M20 20 L60 20 L60 40 " + "Q" * 900_000),
    path("M20 20 L60 20 L60 40 " + "1" * 900_000),
    path("M20 20 L60 20 L60 40 L" + "7" * 9 + " 40"),
    # Changed on 2026-11-16 from h-1e300: a relative h is refused under rule 8 before its
    # number is read, so the number stands after H; the relative case is the last one.
    path("M20 20 L60 20 L60 40 H-1e300"),
    svg("x" * 900_000 + SQUARE_PATH),
    svg("<title>" + "<" * 10 + "</title>"),
    b"\x00" * 900_000,
    b"\xff" * 900_000,
    svg(SQUARE_PATH, head="<?xml " + "v" * 900_000 + "?>"),
    svg(SQUARE_PATH * 2001),
    svg(
        SQUARE_PATH, root=f'{NS} width="{"8" * 900_000}mm" height="61mm" viewBox="0 0 80 61" {MARK}'
    ),
    path("M70 20 h" + " 38e-7" * 100_000 + " v20 z"),
]


@pytest.mark.parametrize("data", MESSAGE_CASES, ids=range(len(MESSAGE_CASES)))
def test_every_message_is_one_short_plain_sentence(data):
    with pytest.raises(ArtworkError) as caught:
        parse_profile_svg(data)
    message = str(caught.value)
    assert message.isascii()
    assert message.isprintable()
    assert len(message) < 200, message[:300]
    assert message[0].isupper()
    assert message.endswith(".")
    # One sentence: no full stop followed by a space and a capital in the middle.
    body = message[:-1]
    assert not any(
        body[i] == "." and body[i + 1] == " " and body[i + 2].isupper()
        for i in range(len(body) - 2)
    ), message


def test_a_message_names_a_forbidden_attribute_as_the_file_writes_it():
    """Defect (minor): the namespace prefix is dropped, so the operator is told about
    an attribute "space" or "base" that appears nowhere in the file under that name."""
    message = rejected(svg(SQUARE_PATH, root=f'{ROOT} xml:space="preserve"'), 4)
    assert "xml:space" in message
    message = rejected(path(SQUARE, ' xml:base="x"'), 6)
    assert "xml:base" in message


# ============================================================ random soundness


def test_random_token_soup_never_crashes_and_never_accepts_a_point_outside():
    """Thousands of random path texts and markup fragments: only ArtworkError, ever."""
    tokens = [
        *"MmLlHhVvCcSsQqTtZzAaEe.,+- \t\n",
        "10",
        "20",
        "40",
        "2",
        "78",
        "9",
        "52",
        "1e1",
        "1e-1",
        ".5",
        "0",
        "1e308",
        "1e309",
        "&#77;",
        "&amp;",
        "-0",
        "0e39",
    ]
    fragments = [
        SQUARE_PATH,
        "<title>",
        "</title>",
        "<desc>",
        "</desc>",
        "<!--",
        "-->",
        "<?x?>",
        "<![CDATA[",
        "]]>",
        "&lt;",
        "&#0;",
        "<path",
        "/>",
        ">",
        'd="',
        '"',
        "<svg>",
        "</svg>",
        ' fill-rule="evenodd"',
        ' id="a"',
        "x:y",
        'xmlns:x="u"',
    ]
    generator = random.Random(20261115)
    window = ProfileLimits().engrave_window_mm
    for i in range(3000):
        if i % 2:
            d = "".join(
                generator.choice(tokens) + generator.choice(["", " "])
                for _ in range(generator.randint(1, 30))
            )
            data = path(d)
        else:
            body = "".join(generator.choice(fragments) for _ in range(generator.randint(1, 8)))
            data = svg(body + SQUARE_PATH)
        outcome, _ = seconds_of(parse_profile_svg, data)
        if isinstance(outcome, ArtworkError):
            assert str(outcome).endswith(".")
            continue
        for x, y in all_points(outcome):
            assert math.isfinite(x)
            assert math.isfinite(y)
            assert window[0] <= x <= window[2]
            assert window[1] <= y <= window[3]
