"""Tests for laserstation.geometry.profile: the only artwork format the station accepts.

Every numbered rule of docs/engraving-profile.md has files that are accepted and files
that are rejected, and each rejection must name the rule that was broken. Whatever this
parser accepts is burned into metal, so the rejecting cases matter most.
"""

from __future__ import annotations

import hashlib
import math
import re

import numpy as np
import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

import laserstation.geometry as geometry
from laserstation.errors import ArtworkError
from laserstation.geometry import profile
from laserstation.geometry.profile import (
    ProfileLimits,
    check_profile_svg,
    parse_profile_svg,
    write_profile_svg,
)
from laserstation.model import Artwork, FilledPath

# ------------------------------------------------------------------------- helpers

HEADER = '<?xml version="1.0" encoding="UTF-8"?>\n'
NAMESPACE = 'xmlns="http://www.w3.org/2000/svg"'
SIZE = 'width="80mm" height="61mm" viewBox="0 0 80 61"'
MARK = 'data-engraving-profile="1"'
ROOT = f"{NAMESPACE} {SIZE} {MARK}"

SQUARE = "M20 20 L60 20 L60 40 L20 40 Z"
SQUARE_RING = ((20.0, 20.0), (60.0, 20.0), (60.0, 40.0), (20.0, 40.0))
SQUARE_PATH = f'<path d="{SQUARE}"/>'

FAR = ProfileLimits(engrave_window_mm=(-1000.0, -1000.0, 1000.0, 1000.0))
"""Limits with a window wide enough to test path syntax near the origin."""


def document(body: str, root: str = ROOT, header: str = HEADER) -> bytes:
    """A whole file. Text that is not ASCII is encoded as UTF-8, as an editor would."""
    return f"{header}<svg {root}>{body}</svg>\n".encode()


def one_path(d: str, attributes: str = "") -> bytes:
    return document(f'<path d="{d}"{attributes}/>')


VALID = document(SQUARE_PATH)


def rings_of(d: str, limits: ProfileLimits = FAR):
    artwork = parse_profile_svg(one_path(d), limits)
    assert len(artwork.paths) == 1
    return artwork.paths[0].rings


def assert_rejected(data: bytes, rule: int, limits: ProfileLimits | None = None) -> None:
    """The file is refused, and the message names this rule of the profile."""
    arguments = (data,) if limits is None else (data, limits)
    with pytest.raises(ArtworkError, match=rf"engraving profile rule {rule}\)"):
        parse_profile_svg(*arguments)


def distance_to_ring(point, ring) -> float:
    """Distance from a point to the closed polyline through ``ring``."""
    px, py = point
    nearest = math.inf
    for i in range(len(ring)):
        ax, ay = ring[i]
        bx, by = ring[(i + 1) % len(ring)]
        dx, dy = bx - ax, by - ay
        length_sq = dx * dx + dy * dy
        t = 0.0 if length_sq == 0.0 else ((px - ax) * dx + (py - ay) * dy) / length_sq
        t = min(1.0, max(0.0, t))
        nearest = min(nearest, math.hypot(px - (ax + t * dx), py - (ay + t * dy)))
    return nearest


def passes_through(ring, point) -> bool:
    """True if the flattened ring comes within the flattening tolerance of ``point``."""
    return distance_to_ring(point, ring) <= 0.01


def signed_area(ring) -> float:
    return 0.5 * sum(
        ring[i][0] * ring[(i + 1) % len(ring)][1] - ring[(i + 1) % len(ring)][0] * ring[i][1]
        for i in range(len(ring))
    )


# ------------------------------------------------------- the document's own example

EXAMPLE = b"""<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="80mm" height="61mm" viewBox="0 0 80 61" data-engraving-profile="1">
  <title>NESSDAN</title>
  <path d="M20 20 L60 20 L60 40 L20 40 Z M25 25 L25 35 L55 35 L55 25 Z" fill-rule="evenodd"/>
  <path d="M30 28 C32 26 38 26 40 28 C42 30 48 30 50 28 L50 32 L30 32 Z"/>
</svg>
"""  # noqa: E501

EXAMPLE_WITH_S = EXAMPLE.replace(b"C42 30 48 30 50 28", b"S48 30 50 28")
"""The document's example as it stood until 2026-11-16, with the second curve written as S."""


def test_example_from_the_profile_document_parses_to_its_two_paths():
    artwork = parse_profile_svg(EXAMPLE)

    assert isinstance(artwork, Artwork)
    assert (artwork.face_width_mm, artwork.face_height_mm) == (80.0, 61.0)
    assert artwork.sha256 == hashlib.sha256(EXAMPLE).hexdigest()
    frame, wave = artwork.paths
    assert frame == FilledPath(
        rings=(SQUARE_RING, ((25.0, 25.0), (25.0, 35.0), (55.0, 35.0), (55.0, 25.0))),
        fill_rule="evenodd",
    )
    assert wave.fill_rule == "nonzero"
    assert len(wave.rings) == 1


def test_example_curves_are_flattened_along_the_true_curves():
    wave = parse_profile_svg(EXAMPLE).paths[1].rings[0]

    # C from (30,28) by (32,26) (38,26) to (40,28): its middle is (35, 26.5).
    # The second C goes on by (42,30) and (48,30) to (50,28): its middle is (45, 29.5).
    # With its first control point at its start (40,28) it would be (44.5, 28.75).
    # (Changed on 2026-11-16: the second curve was "S48 30 50 28", which mirrored (38,26)
    # to (42,30). Rule 8 refuses S now; this is the same curve with its control points.)
    assert wave[0] == (30.0, 28.0)
    assert wave[-2:] == ((50.0, 32.0), (30.0, 32.0))
    assert (40.0, 28.0) in wave
    assert (50.0, 28.0) in wave
    assert passes_through(wave, (35.0, 26.5))
    assert passes_through(wave, (45.0, 29.5))
    assert not passes_through(wave, (44.5, 28.75))
    assert min(y for _, y in wave) == pytest.approx(26.5, abs=0.01)


def test_the_example_as_it_was_written_with_s_is_refused():
    # Decided on 2026-11-16: profile version 1 has no smooth curves. The example was accepted
    # in this form until then.
    with pytest.raises(ArtworkError) as refused:
        parse_profile_svg(EXAMPLE_WITH_S)

    assert str(refused.value) == (
        "A path has the smooth curve command S; write the curve as C with both of its "
        "control points (engraving profile rule 8)."
    )


def test_result_holds_tuples_of_float_pairs():
    artwork = parse_profile_svg(one_path("M20 20 L60 20 Q70 30 60 40 Z"))

    assert isinstance(artwork.paths, tuple)
    for path in artwork.paths:
        assert isinstance(path.rings, tuple)
        for ring in path.rings:
            assert isinstance(ring, tuple)
            assert all(isinstance(point, tuple) and len(point) == 2 for point in ring)
            assert all(type(value) is float for point in ring for value in point)


def test_hash_is_of_the_bytes_exactly_as_given():
    with_comment = VALID.replace(b"<path", b"<!-- same picture --><path")

    plain = parse_profile_svg(VALID)
    commented = parse_profile_svg(with_comment)

    assert plain.paths == commented.paths
    assert plain.sha256 == hashlib.sha256(VALID).hexdigest()
    assert commented.sha256 == hashlib.sha256(with_comment).hexdigest()
    assert plain.sha256 != commented.sha256


def test_check_is_parse_with_the_result_thrown_away():
    assert check_profile_svg(VALID) is None
    assert check_profile_svg(one_path("M0 0 L80 0 L80 61 Z"), FAR) is None

    with pytest.raises(ArtworkError, match=r"engraving profile rule 11\)"):
        check_profile_svg(one_path("M0 0 L80 0 L80 61 Z"))


def test_artwork_must_be_given_as_bytes():
    with pytest.raises(TypeError, match="bytes"):
        parse_profile_svg(VALID.decode())


# --------------------------------------------------------------- rule 1: the file


def test_file_of_exactly_the_size_limit_is_accepted_and_one_byte_more_is_not():
    assert parse_profile_svg(VALID, ProfileLimits(max_bytes=len(VALID))).paths

    assert_rejected(VALID, 1, ProfileLimits(max_bytes=len(VALID) - 1))


def test_default_size_limit_is_one_million_bytes():
    padding = 1_000_000 - len(VALID) - len("<!---->")
    at_limit = VALID.replace(b"<path", b"<!--" + b"x" * padding + b"--><path")
    over_limit = at_limit.replace(b"<!--", b"<!--x")
    assert len(at_limit) == 1_000_000
    assert len(over_limit) == 1_000_001

    assert parse_profile_svg(at_limit).paths
    assert_rejected(over_limit, 1)


@pytest.mark.parametrize(
    "header",
    [
        "",
        '<?xml version="1.0"?>',
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<?xml version="1.0" encoding="utf-8"?>',
        "<?xml version='1.0' encoding='UTF-8' standalone='yes'?>",
        '<?xml version = "1.0"\n  encoding = "Utf-8"\tstandalone="no" ?>\n',
        "  \n\t",
    ],
    ids=["none", "no encoding", "UTF-8", "utf-8", "single quotes", "spread out", "blank lines"],
)
def test_file_is_accepted_with_or_without_an_xml_declaration(header):
    assert parse_profile_svg(document(SQUARE_PATH, header=header)).paths[0].rings == (SQUARE_RING,)


def test_line_endings_may_be_cr_lf():
    data = VALID.replace(b"\n", b"\r\n").replace(b"<path", b"\r\n  <path")

    assert parse_profile_svg(data).paths[0].rings == (SQUARE_RING,)


@pytest.mark.parametrize("header", [HEADER, ""], ids=["and declaration", "alone"])
def test_byte_order_mark_is_rejected(header):
    data = document(SQUARE_PATH, header="\N{BYTE ORDER MARK}" + header)
    assert data.startswith(b"\xef\xbb\xbf")

    assert_rejected(data, 1)


def test_title_must_be_ascii_like_the_rest_of_the_file():
    # A buyer's text belongs in the job's label. ASCII keeps the file's hash the same
    # whether it travels as bytes or inside JSON.
    for text in ("Zo\xeb", "\N{BLACK STAR}", "\U0001f3ae", "caf\xe9"):
        assert_rejected(document(f"<title>{text}</title>" + SQUARE_PATH), 1)


@pytest.mark.parametrize(
    "body",
    [
        "<!-- 2 \N{EN DASH} 78 mm -->" + SQUARE_PATH,
        "<desc>\xa0</desc>" + SQUARE_PATH,
        f'<path id="\xe9" d="{SQUARE}"/>',
        f'<path d="{SQUARE}\xa0"/>',
        "\xe9" + SQUARE_PATH,
    ],
    ids=["comment", "desc", "id", "path data", "between elements"],
)
def test_character_that_is_not_ascii_is_rejected_wherever_it_is(body):
    assert_rejected(document(body), 1)


def test_every_byte_from_0x80_up_is_rejected():
    for value in range(0x80, 0x100):
        data = VALID.replace(b"<path", b"<!--" + bytes([value]) + b"--><path")
        assert_rejected(data, 1)

    assert_rejected(VALID + b"\xff", 1)
    assert_rejected(b"\xc0\xaf" + VALID, 1)


def test_references_keep_the_file_ascii_and_are_plain_xml():
    title = "<title>A &amp; B &lt;3 &gt; &quot;x&quot; &apos;y&apos; Zo&#235; &#x2605;</title>"

    assert parse_profile_svg(document(title + SQUARE_PATH)).paths[0].rings == (SQUARE_RING,)
    # &#77; is the letter M: the XML reader hands path data over with references resolved.
    assert rings_of("&#77;10 10 &#x4c;20 10 L20 20 Z") == (TRIANGLE,)


@pytest.mark.parametrize("value", [*range(0x00, 0x09), 0x0B, 0x0C, *range(0x0E, 0x20)])
def test_control_character_is_rejected_as_a_byte_and_as_a_reference(value):
    # XML allows only tab, line feed and carriage return below 0x20.
    assert_rejected(VALID.replace(b"<path", bytes([value]) + b"<path"), 1)
    assert_rejected(document(f"<title>a{chr(value)}b</title>" + SQUARE_PATH), 1)
    assert_rejected(document(f"<title>&#{value};</title>" + SQUARE_PATH), 1)
    assert_rejected(one_path(f"{SQUARE}&#{value};"), 1)


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be", "utf-32"])
def test_other_unicode_encodings_are_rejected(encoding):
    # utf-16-le and utf-16-be have no byte order mark, and ASCII text in them is valid
    # UTF-8 full of zero bytes. An XML parser would detect UTF-16 by itself and read on.
    assert_rejected(VALID.decode().encode(encoding), 1)


def test_file_with_a_zero_byte_is_rejected():
    assert_rejected(VALID.replace(b"<path", b"\x00<path"), 1)


def test_doctype_hidden_in_utf16_never_reaches_the_xml_parser():
    # The byte scan for <!DOCTYPE cannot see this one. It must still be refused before
    # any parser expands the entity.
    bomb = (
        '<!DOCTYPE svg [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]>'
        f"<svg {ROOT}><title>&b;</title>{SQUARE_PATH}</svg>"
    ).encode("utf-16-le")
    assert b"<!DOCTYPE" not in bomb
    assert b"<!ENTITY" not in bomb

    assert_rejected(bomb, 1)


@pytest.mark.parametrize(
    "name",
    [
        *("ISO-8859-1", "latin1", "UTF-16", "UTF-16LE", "US-ASCII", "ascii", "utf8", "UTF-7"),
        *("cp037", "", " UTF-8", "UTF-8 ", "UTF_8", "UTF8", "UTF-8;", "x-user-defined"),
    ],
)
def test_declared_encoding_other_than_utf8_is_rejected(name):
    # A pure ASCII file reads the same in many encodings, but not in all of them. Only the
    # one spelling is allowed, so no two readers can take the same bytes for two pictures.
    assert_rejected(document(SQUARE_PATH, header=f'<?xml version="1.0" encoding="{name}"?>'), 1)
    assert_rejected(document(SQUARE_PATH, header=f"<?xml version='1.0' encoding='{name}'?>"), 1)


@pytest.mark.parametrize(
    "header",
    [
        '<?xml version="1.1"?>',
        '<?xml version="1.1" encoding="UTF-8"?>',
        '<?xml version="2.0"?>',
        '<?xml version="1"?>',
        '<?xml encoding="UTF-8"?>',
        '<?xml encoding="UTF-8" version="1.0"?>',
        '<?xml version="1.0" standalone="maybe"?>',
        '<?xml version="1.0" standalone="yes" encoding="UTF-8"?>',
        '<?xml version="1.0" encoding="UTF-8" encoding="UTF-8"?>',
        '<?xml version="1.0" charset="UTF-8"?>',
        '<?xml version="1.0"encoding="UTF-8"?>',
        "<?xml version=1.0?>",
        "<?xml?>",
        "<?xml ?>",
        '<?xml version="1.0"',
        '<?xml version="1.0">',
    ],
)
def test_xml_declaration_other_than_version_1_0_in_utf8_is_rejected(header):
    # The XML parser underneath reads version 1.1 files without complaint, and XML 1.1
    # allows control characters that 1.0 does not.
    assert_rejected(document(SQUARE_PATH, header=header), 1)


@pytest.mark.parametrize("before", ["\n", " ", "<!-- first -->"])
def test_xml_declaration_that_is_not_at_the_very_start_is_rejected(before):
    with pytest.raises(ArtworkError, match=r"engraving profile rule [12]\)"):
        parse_profile_svg(document(SQUARE_PATH, header=before + HEADER))


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"   ",
        b"hello",
        VALID[:-8],
        VALID + b"<svg/>",
        VALID + b"trailing text",
        document('<path d="M20 20 L60 20 L60 40 Z">'),
        document('<path d="M20 20 L60 20 L60 40 Z" d="M20 20 L60 20 L60 40 Z"/>'),
        document("<path d=M20/>"),
        document("<title>&nbsp;</title>" + SQUARE_PATH),
        document("<title>a < b</title>" + SQUARE_PATH),
        document("<title>a & b</title>" + SQUARE_PATH),
        document(SQUARE_PATH, header='<?xml version="1.0" encoding="UTF-8"?><?xml version="1.0"?>'),
        document("<title>one</desc>" + SQUARE_PATH),
        document(f'<path d="{SQUARE}/>'),
        document(f'<path d="{SQUARE}"id="a"/>'),
        document(f'<path d="{SQUARE} < 5"/>'),
        document("<!-- a -- b -->" + SQUARE_PATH),
        document("<!-- never closed" + SQUARE_PATH),
        document("<title>&#xD800;</title>" + SQUARE_PATH),
        document("<title>&#1114112;</title>" + SQUARE_PATH),
    ],
    ids=[
        "empty",
        "blank",
        "not xml",
        "cut short",
        "second root",
        "text after root",
        "unclosed element",
        "attribute twice",
        "unquoted attribute",
        "undefined entity",
        "bare less-than",
        "bare ampersand",
        "two declarations",
        "mismatched end tag",
        "attribute never closed",
        "attributes run together",
        "less-than in attribute",
        "two hyphens in comment",
        "comment never closed",
        "reference to a surrogate",
        "reference past the last character",
    ],
)
def test_xml_that_is_not_well_formed_is_rejected(data):
    assert_rejected(data, 1)


# ------------------------------------- rule 2: no doctype, entities or instructions


def test_doctype_is_rejected():
    data = document(
        SQUARE_PATH,
        header=HEADER
        + '<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" '
        + '"http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd">',
    )

    assert_rejected(data, 2)


def test_entity_expansion_bomb_is_rejected():
    bomb = (
        '<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY a "aaaaaaaaaa">'
        '<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;"><!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;">]>'
        f"<svg {ROOT}><title>&c;</title>{SQUARE_PATH}</svg>"
    ).encode()

    assert_rejected(bomb, 2)


@pytest.mark.parametrize("marker", ["<!DOCTYPE", "<!ENTITY"])
def test_doctype_and_entity_markers_are_rejected_anywhere_even_where_xml_ignores_them(marker):
    # The bytes are refused before any XML is read, so nothing depends on a parser
    # agreeing about where a comment ends.
    assert_rejected(document(f'<!-- {marker} x "y"> -->' + SQUARE_PATH), 2)
    assert_rejected(document(f"<!--{marker}-->" + SQUARE_PATH), 2)
    assert_rejected(document(SQUARE_PATH) + f"<!-- {marker} -->".encode(), 2)
    assert_rejected(document(SQUARE_PATH, header=f"{marker} svg>"), 2)


@pytest.mark.parametrize("marker", ["<!doctype svg>", "<!Doctype svg>", "<! DOCTYPE svg>"])
def test_doctype_in_any_other_spelling_is_not_xml(marker):
    assert_rejected(document(SQUARE_PATH, header=marker), 1)


def test_escaped_marker_text_in_a_title_is_only_text():
    data = document("<title>&lt;!DOCTYPE and &lt;!ENTITY</title>" + SQUARE_PATH)

    assert parse_profile_svg(data).paths[0].rings == (SQUARE_RING,)


@pytest.mark.parametrize(
    "data",
    [
        document(SQUARE_PATH, header=HEADER + '<?xml-stylesheet href="style.css"?>'),
        document("<?laser power=100?>" + SQUARE_PATH),
        document(SQUARE_PATH).replace(b"</svg>\n", b"</svg><?after the root?>"),
        document(SQUARE_PATH, header="<?php echo 1 ?>"),
        document(SQUARE_PATH, header='<?xml-stylesheet href="style.css"?>'),
        document(f'<path d="{SQUARE}"><?note?></path>'),
        document("<title><?note?></title>" + SQUARE_PATH),
    ],
    ids=[
        "before the root",
        "inside the root",
        "after the root",
        "instead of a declaration",
        "stylesheet first",
        "inside a path",
        "inside a title",
    ],
)
def test_processing_instruction_is_rejected(data):
    assert_rejected(data, 2)


def test_comments_are_allowed_anywhere_and_ignored():
    data = (
        HEADER
        + "<!-- before -->"
        + f"<svg {ROOT}><!-- inside -->{SQUARE_PATH}<!-- <rect/> <?pi?> --></svg>"
        + "<!-- after -->"
    ).encode()

    assert parse_profile_svg(data).paths[0].rings == (SQUARE_RING,)


def test_path_inside_a_comment_is_not_engraved():
    data = document(f'<!-- <path d="M30 30 L40 30 L40 40 Z"/> -->{SQUARE_PATH}')

    assert parse_profile_svg(data).paths == (FilledPath(rings=(SQUARE_RING,)),)


# ------------------------------------------------------- rule 3: the root element


@pytest.mark.parametrize(
    "data",
    [
        document(SQUARE_PATH, root=f"{SIZE} {MARK}"),
        document(SQUARE_PATH, root=f'xmlns="http://www.w3.org/1999/xhtml" {SIZE} {MARK}'),
        document(SQUARE_PATH, root=f'xmlns="http://www.w3.org/2000/svg/" {SIZE} {MARK}'),
        document(SQUARE_PATH, root=f'xmlns="HTTP://WWW.W3.ORG/2000/SVG" {SIZE} {MARK}'),
        f"{HEADER}<g {ROOT}>{SQUARE_PATH}</g>".encode(),
        f'{HEADER}<path {NAMESPACE} d="{SQUARE}"/>'.encode(),
        f"{HEADER}<html><svg {ROOT}>{SQUARE_PATH}</svg></html>".encode(),
        f"{HEADER}<SVG {ROOT}>{SQUARE_PATH}</SVG>".encode(),
    ],
    ids=[
        "no namespace",
        "xhtml namespace",
        "namespace with a slash",
        "namespace in capitals",
        "g as root",
        "path as root",
        "wrapped in html",
        "SVG in capitals",
    ],
)
def test_root_that_is_not_svg_in_the_svg_namespace_is_rejected(data):
    assert_rejected(data, 3)


# ---------------------------------------------------- rule 4: the root's attributes


@pytest.mark.parametrize(
    "size",
    [
        'width="80mm" height="61mm" viewBox="0 0 80 61"',
        'width="80.0mm" height="61.00mm" viewBox="0 0 80 61"',
        'width="80mm" height="61mm" viewBox="0.0 0.00 80.0 61.000"',
        'width="080mm" height="061.0mm" viewBox="00 0 080 61"',
        # The longest numbers rule 4 allows: 7 digits before the point and 12 after it.
        'width="0000080.000000000000mm" height="0000061.000000000000mm" '
        'viewBox="0000000.000000000000 0 0000080.000000000000 61"',
        "width='80mm' height='61mm' viewBox='0 0 80 61'",
        'viewBox="0 0 80 61" height="61mm" width="80mm"',
        'width="80mm"\n     height="61mm"\n\tviewBox="0 0 80 61"',
    ],
)
def test_face_size_may_be_written_with_decimals_and_in_any_order(size):
    data = document(SQUARE_PATH, root=f"{MARK} {size} {NAMESPACE}")

    assert parse_profile_svg(data).paths[0].rings == (SQUARE_RING,)


def test_line_break_typed_inside_the_view_box_is_a_space_to_xml():
    # XML turns a line break or tab typed inside an attribute value into one space before
    # anyone sees the value. Written as a reference (&#10;) it stays a line break, and
    # that is refused below.
    root = f'{NAMESPACE} width="80mm" height="61mm" {MARK} viewBox="0 0\n80\t61"'

    assert parse_profile_svg(document(SQUARE_PATH, root=root)).paths[0].rings == (SQUARE_RING,)
    assert_rejected(document(SQUARE_PATH, root=root.replace("\n", "&#10;")), 4)
    assert_rejected(document(SQUARE_PATH, root=root.replace("\t", "&#9;")), 4)


@pytest.mark.parametrize(
    "root",
    [
        f'{NAMESPACE} height="61mm" viewBox="0 0 80 61" {MARK}',
        f'{NAMESPACE} width="80mm" viewBox="0 0 80 61" {MARK}',
        f'{NAMESPACE} width="80mm" height="61mm" {MARK}',
        f"{NAMESPACE} {SIZE}",
    ],
    ids=["no width", "no height", "no viewBox", "no profile mark"],
)
def test_missing_root_attribute_is_rejected(root):
    assert_rejected(document(SQUARE_PATH, root=root), 4)


@pytest.mark.parametrize(
    "extra",
    [
        'version="1.1"',
        'id="art"',
        'fill="black"',
        'style="fill:red"',
        'transform="scale(2)"',
        'preserveAspectRatio="none"',
        'x="5"',
        'xml:space="preserve"',
        'xmlns:xlink="http://www.w3.org/1999/xlink"',
        'xmlns:svg="http://www.w3.org/2000/svg"',
        'data-other="1"',
        'viewbox="0 0 80 61"',
    ],
)
def test_extra_root_attribute_is_rejected(extra):
    assert_rejected(document(SQUARE_PATH, root=f"{ROOT} {extra}"), 4)


def test_prefixed_svg_elements_are_rejected():
    # Namespace-correct XML, but a page that inlines the file as HTML would show nothing,
    # so the picture an owner approves could differ from what is engraved.
    data = (
        f'{HEADER}<s:svg xmlns:s="http://www.w3.org/2000/svg" {SIZE} {MARK}>'
        f'<s:path d="{SQUARE}"/></s:svg>'
    ).encode()

    assert_rejected(data, 4)


@pytest.mark.parametrize(
    ("attribute", "value"),
    [
        ("width", "81mm"),
        ("width", "80"),
        ("width", "80px"),
        ("width", "80 mm"),
        ("width", " 80mm"),
        ("width", "80mm "),
        ("width", "8e1mm"),
        ("width", "+80mm"),
        ("width", "80.mm"),
        ("width", "80MM"),
        ("width", "8cm"),
        ("width", "100%"),
        ("width", ""),
        ("width", "80mm&#10;"),
        ("height", "62mm"),
        ("height", "61"),
        ("height", "80mm"),
        ("viewBox", "0 0 81 62"),
        ("viewBox", "-0.5 -0.5 81 62"),
        ("viewBox", "0 0 61 80"),
        ("viewBox", "1 0 80 61"),
        ("viewBox", "0 0 80"),
        ("viewBox", "0 0 80 61 0"),
        ("viewBox", "0,0,80,61"),
        ("viewBox", "0 0 80 61 "),
        ("viewBox", " 0 0 80 61"),
        ("viewBox", "0 0 8e1 61"),
        ("viewBox", "0 0 80mm 61mm"),
        ("viewBox", "0&#160;0&#160;80&#160;61"),
        ("viewBox", "0  0 80 61"),
        ("viewBox", "0 0 80  61"),
        ("viewBox", "0 0 160 122"),
        ("viewBox", "0 0 +80 61"),
        ("viewBox", "0 0 80. 61"),
        ("viewBox", "0 0 80 .61e2"),
        ("viewBox", "-0 0 80 61"),
        ("viewBox", "0 0 80 61;"),
        ("viewBox", "0 0 &#1640;&#1632; 61"),
        ("viewBox", "0 0 80 61&#10;"),
        ("viewBox", ""),
        # Added on 2026-11-16: the numbers of the root follow rule 9's digit limits. Chrome
        # ignores a viewBox with this 43-digit 80 and draws the artwork at a quarter of its
        # size, so the owner would approve a picture that is not what gets burned.
        ("viewBox", "0 0 " + "0" * 41 + "80 61"),
        ("viewBox", "0 0 00000080 61"),
        ("viewBox", "0 0 80.0000000000000 61"),
        ("viewBox", "00000000 0 80 61"),
        ("width", "00000080mm"),
        ("width", "80.0000000000000mm"),
        ("height", "0" * 41 + "61mm"),
        ("width", "&#65304;&#65296;mm"),
        ("width", "80m"),
        ("width", "mm"),
        ("width", ".mm"),
        ("width", "80.0.0mm"),
        ("width", "80_0mm"),
        ("width", "0x50mm"),
        ("width", "80mm;"),
        ("width", "80mmm"),
        ("width", "-80mm"),
        ("width", "nanmm"),
        ("width", "infmm"),
        ("width", "80.0001mm"),
        ("height", "61.0001mm"),
        ("height", "60.9999mm"),
        ("height", "61mm&#10;"),
        ("data-engraving-profile", "2"),
        ("data-engraving-profile", "1.0"),
        ("data-engraving-profile", "01"),
        ("data-engraving-profile", " 1"),
        ("data-engraving-profile", ""),
    ],
)
def test_wrong_root_attribute_value_is_rejected(attribute, value):
    values = {
        "width": "80mm",
        "height": "61mm",
        "viewBox": "0 0 80 61",
        "data-engraving-profile": "1",
    }
    values[attribute] = value
    root = NAMESPACE + "".join(f' {name}="{text}"' for name, text in values.items())

    assert_rejected(document(SQUARE_PATH, root=root), 4)


def test_face_size_must_match_the_face_the_station_is_set_up_for():
    wide = ProfileLimits(
        face_width_mm=100.0, face_height_mm=50.5, engrave_window_mm=(0.0, 0.0, 100.0, 50.5)
    )
    data = document(
        '<path d="M0 0 L100 0 L100 50.5 Z"/>',
        root=f'{NAMESPACE} width="100mm" height="50.5mm" viewBox="0 0 100 50.5" {MARK}',
    )

    artwork = parse_profile_svg(data, wide)

    assert (artwork.face_width_mm, artwork.face_height_mm) == (100.0, 50.5)
    assert artwork.paths[0].rings == (((0.0, 0.0), (100.0, 0.0), (100.0, 50.5)),)
    assert_rejected(data, 4)
    assert_rejected(VALID, 4, wide)


# ------------------------------------------------------------ rule 5: the children


def test_titles_and_descriptions_are_allowed_and_ignored():
    body = (
        "<title>One</title><desc>A square</desc>"
        + SQUARE_PATH
        + '<title id="t" lang="en"/><desc>&lt;rect/&gt; &amp; more\n</desc><title>Two</title>'
        + "<desc></desc><title> </title>"
    )

    assert parse_profile_svg(document(body)).paths == (FilledPath(rings=(SQUARE_RING,)),)


def test_white_space_between_elements_is_ignored():
    data = document(f"\n  <title>a</title>\r\n\t{SQUARE_PATH} &#32;&#9;&#10;&#13; <!-- note -->\n")

    assert parse_profile_svg(data).paths == (FilledPath(rings=(SQUARE_RING,)),)


@pytest.mark.parametrize(
    "body",
    [
        f"\n  stray words\n  {SQUARE_PATH}",
        f"{SQUARE_PATH}x",
        f"<title>a</title>.{SQUARE_PATH}",
        f"{SQUARE_PATH}&#160;",
        f"{SQUARE_PATH}&amp;",
        f'<path d="{SQUARE}">x</path>',
        f'<path d="{SQUARE}"> M0 0 </path>',
        f'<path d="{SQUARE}"><!-- fine -->&#8203;</path>',
    ],
    ids=[
        "words before a path",
        "letter after a path",
        "full stop after a title",
        "no-break space",
        "ampersand",
        "letter in a path",
        "path data in a path",
        "zero-width space in a path",
    ],
)
def test_text_anywhere_but_in_a_title_or_desc_is_rejected(body):
    # Under the root there are elements and nothing else, and a path holds nothing. A
    # browser would ignore such text, but so small a format has no reason to carry it.
    assert_rejected(document(body), 5)


@pytest.mark.parametrize(
    "body",
    [
        "<title><![CDATA[x]]></title>" + SQUARE_PATH,
        "<desc><![CDATA[<rect/> & more]]></desc>" + SQUARE_PATH,
        "<![CDATA[ ]]>" + SQUARE_PATH,
        f'<path d="{SQUARE}"><![CDATA[]]></path>',
        "<!-- <![CDATA[ -->" + SQUARE_PATH,
    ],
    ids=["in a title", "in a desc", "under the root", "in a path", "in a comment"],
)
def test_cdata_section_is_rejected(body):
    # CDATA is XML, but one more way of writing text that the profile has no use for and
    # that a second, simpler reader of the same file would have to get exactly right.
    assert_rejected(document(body), 1)


@pytest.mark.parametrize(
    "element",
    [
        '<rect x="20" y="20" width="10" height="10"/>',
        '<circle cx="40" cy="30" r="5"/>',
        '<ellipse cx="40" cy="30" rx="5" ry="3"/>',
        '<line x1="20" y1="20" x2="30" y2="30"/>',
        '<polygon points="20,20 30,20 30,30"/>',
        '<polyline points="20,20 30,20 30,30"/>',
        '<text x="20" y="20">NESSDAN</text>',
        '<image href="a.png" width="10" height="10"/>',
        '<use href="#a"/>',
        "<style>path{fill:red}</style>",
        "<script>alert(1)</script>",
        "<defs/>",
        "<metadata/>",
        f"<g>{SQUARE_PATH}</g>",
        f"<g><g>{SQUARE_PATH}</g></g>",
        f"<svg>{SQUARE_PATH}</svg>",
        f"<a>{SQUARE_PATH}</a>",
        '<clipPath id="c"/>',
        "<PATH/>",
        f'<path xmlns="urn:example:other" d="{SQUARE}"/>',
        f'<path xmlns="" d="{SQUARE}"/>',
        "<foreignObject/>",
    ],
)
def test_any_element_other_than_path_title_and_desc_is_rejected(element):
    assert_rejected(document(SQUARE_PATH + element), 5)
    assert_rejected(document(element + SQUARE_PATH), 5)


@pytest.mark.parametrize(
    "body",
    [
        f'<path d="{SQUARE}"><title>inside</title></path>',
        f'<path d="{SQUARE}"><animate attributeName="d"/></path>',
        f'<path d="{SQUARE}"><path d="{SQUARE}"/></path>',
        f"<title><tspan>N</tspan></title>{SQUARE_PATH}",
        f"<desc>{SQUARE_PATH}</desc>{SQUARE_PATH}",
        f"<title><a><b><c/></b></a></title>{SQUARE_PATH}",
    ],
    ids=["title in path", "animate in path", "path in path", "in title", "in desc", "deep"],
)
def test_nesting_is_rejected(body):
    assert_rejected(document(body), 5)


def test_path_may_be_written_with_an_end_tag_and_white_space_inside():
    data = document(f'<path d="{SQUARE}"></path><path d="{SQUARE}">\n</path>')

    assert parse_profile_svg(data).paths == (FilledPath(rings=(SQUARE_RING,)),) * 2


@pytest.mark.parametrize(
    ("body", "rule"),
    [
        (f'<path xmlns="http://www.w3.org/2000/svg" d="{SQUARE}"/>', 6),
        (f'<path xmlns:x="urn:example:x" d="{SQUARE}"/>', 6),
        (f'<title xmlns="http://www.w3.org/2000/svg">a</title>{SQUARE_PATH}', 5),
        (f'<desc xmlns:x="urn:example:x">a</desc>{SQUARE_PATH}', 5),
    ],
    ids=["svg again on a path", "prefix on a path", "svg again on a title", "prefix on a desc"],
)
def test_namespace_declared_below_the_root_is_rejected(body, rule):
    # The file has one namespace, declared once, on the root. Anything more is a way to
    # make two readers disagree about which elements are SVG.
    assert_rejected(document(body), rule)


@pytest.mark.parametrize("body", ["", "<title>Empty</title>", "<desc/>", "   ", "<!-- path -->"])
def test_file_without_a_path_is_rejected(body):
    assert_rejected(document(body), 5)


# ------------------------------------------------------ rule 6: a path's attributes


def test_fill_rule_defaults_to_nonzero_and_may_be_given():
    body = (
        f'<path d="{SQUARE}"/>'
        f'<path d="{SQUARE}" fill-rule="nonzero"/>'
        f'<path fill-rule="evenodd" d="{SQUARE}"/>'
    )

    rules = [path.fill_rule for path in parse_profile_svg(document(body)).paths]

    assert rules == ["nonzero", "nonzero", "evenodd"]


def test_id_is_allowed_and_ignored():
    data = document(
        f'<path id="frame &amp; more" d="{SQUARE}" fill-rule="evenodd"/>'
        f'<path d="{SQUARE}" id=""/><path id="frame &amp; more" d="{SQUARE}"/>'
    )

    assert parse_profile_svg(data).paths == (
        FilledPath(rings=(SQUARE_RING,), fill_rule="evenodd"),
        FilledPath(rings=(SQUARE_RING,)),
        FilledPath(rings=(SQUARE_RING,)),
    )


def test_path_without_d_is_rejected():
    assert_rejected(document("<path/>"), 6)
    assert_rejected(document(SQUARE_PATH + '<path fill-rule="evenodd" id="x"/>'), 6)


@pytest.mark.parametrize(
    "attribute",
    [
        'fill="black"',
        'fill="none"',
        'stroke="black"',
        'stroke-width="0.3"',
        'style="fill:none"',
        'class="st0"',
        'transform="translate(5 5)"',
        'opacity="0.5"',
        'display="none"',
        'visibility="hidden"',
        'clip-path="url(#c)"',
        'clip-rule="evenodd"',
        'pathLength="10"',
        'D="M0 0"',
        'xml:space="preserve"',
        'xmlns:x="urn:example:x"',
        'xmlns:x="urn:example:x" x:note="hello"',
        'data-note="hello"',
        'fill-rule="winding"',
        'fill-rule="EVENODD"',
        'fill-rule=" evenodd"',
        'fill-rule="evenodd "',
        'fill-rule=""',
        'fill-rule="inherit"',
    ],
)
def test_any_other_path_attribute_or_fill_rule_is_rejected(attribute):
    assert_rejected(one_path(SQUARE, " " + attribute), 6)


# ------------------------------------------------------------------ rule 7: limits


def test_path_count_at_the_limit_is_accepted_and_one_more_is_not():
    three = ProfileLimits(max_paths=3)

    assert len(parse_profile_svg(document(SQUARE_PATH * 3), three).paths) == 3
    assert_rejected(document(SQUARE_PATH * 4), 7, three)


def test_default_path_limit_is_two_thousand():
    assert len(parse_profile_svg(document(SQUARE_PATH * 2000)).paths) == 2000
    assert_rejected(document(SQUARE_PATH * 2001), 7)


def test_paths_that_draw_nothing_still_count_toward_the_limit():
    assert_rejected(document('<path d=""/>' * 3 + SQUARE_PATH), 7, ProfileLimits(max_paths=3))


def test_command_count_at_the_limit_is_accepted_and_one_more_is_not():
    # M, L, L, L, Z: five commands.
    assert parse_profile_svg(VALID, ProfileLimits(max_commands=5)).paths
    assert_rejected(VALID, 7, ProfileLimits(max_commands=4))


def test_repeated_arguments_count_as_commands():
    # One letter M with four pairs is a move and three lines; with Z, five commands.
    implicit = one_path("M20 20 60 20 60 40 20 40 Z")

    assert parse_profile_svg(implicit, ProfileLimits(max_commands=5)).paths
    assert_rejected(implicit, 7, ProfileLimits(max_commands=4))


def test_commands_are_counted_over_the_whole_file():
    two = document(SQUARE_PATH * 2)

    assert parse_profile_svg(two, ProfileLimits(max_commands=10)).paths
    assert_rejected(two, 7, ProfileLimits(max_commands=9))


def test_default_command_limit_is_two_hundred_thousand():
    # Four commands for the triangle, a move, and then 199,995 more: 200,000 in all.
    triangle = "M20 20 L60 20 L60 40 Z M20 20"
    kept = (((20.0, 20.0), (60.0, 20.0), (60.0, 40.0)),)

    # " H20" is a command with its letter; " 9 9" repeats the move's arguments as a line.
    # Anything longer would pass the size limit before the command limit. (Changed on
    # 2026-11-16 from " h0": rule 8 refuses relative commands now.)
    for one_more in (" H20", " 9 9"):
        at_limit = one_path(triangle + one_more * 199_995)
        assert parse_profile_svg(at_limit).paths[0].rings == kept
        assert_rejected(one_path(triangle + one_more * 199_996), 7)


def test_point_count_after_flattening_is_limited():
    # Rule 7 (in the profile document since 2026-11-16). Without it a file of a few hundred
    # kilobytes, all curves, flattens to millions of points and exhausts the Pi's memory.
    # The square is 4 points. The curve from (20,20) to (60,20) flattens to dozens.
    curve = one_path("M20 20 Q40 10 60 20 L40 40 Z")
    points = sum(len(ring) for ring in parse_profile_svg(curve).paths[0].rings)
    assert points > 20

    assert parse_profile_svg(VALID, ProfileLimits(max_points=4)).paths
    assert_rejected(VALID, 7, ProfileLimits(max_points=3))
    assert parse_profile_svg(curve, ProfileLimits(max_points=points)).paths
    assert_rejected(curve, 7, ProfileLimits(max_points=points - 1))
    assert_rejected(document(SQUARE_PATH * 2), 7, ProfileLimits(max_points=7))
    assert parse_profile_svg(document(SQUARE_PATH * 2), ProfileLimits(max_points=8)).paths


def test_a_curve_drawn_as_a_straight_line_still_counts_every_step():
    # The backend and the admin page count points the way rule 7 says, so the station must
    # count exactly that: one for the move, one for each line, and for a curve the number
    # of equal steps it is cut into. Q from (20,20) with control (21,20) to (40,20) is
    # straight, but its second difference is 18: sqrt(2 * 18 / (8 * 0.01)) = 21.2, so 22.
    straight = one_path("M20 20 Q21 20 40 20 L20 30 Z")

    assert parse_profile_svg(straight, ProfileLimits(max_points=24)).paths
    assert_rejected(straight, 7, ProfileLimits(max_points=23))


def test_points_count_as_they_are_made_even_if_they_are_dropped_afterwards():
    # Five points are made: the fifth repeats the first and is then left out of the ring.
    closed_by_hand = one_path(f"{SQUARE[:-2]} L20 20 Z")

    assert parse_profile_svg(closed_by_hand, ProfileLimits(max_points=5)).paths[0].rings == (
        SQUARE_RING,
    )
    assert_rejected(closed_by_hand, 7, ProfileLimits(max_points=4))


def test_default_point_limit_stops_a_small_file_that_flattens_to_millions_of_points():
    # Each curve swings 20 mm out and back inside the window and needs 45 chords:
    # sqrt(2 * 80 / (8 * 0.01)) = 44.7. 30,000 of them make 1,350,000 points. (Changed on
    # 2026-11-16 from "q20 40 40 0 q-20 -40 -40 0", the same curves written relative, which
    # rule 8 refuses now.)
    swings = "Q40 70 60 30 Q40 -10 20 30 " * 15_000
    data = one_path(f"M20 30 {swings}Z")
    assert len(data) < 500_000

    assert_rejected(data, 7)


# -------------------------------------------------------------- rule 8: commands

TRIANGLE = ((10.0, 10.0), (20.0, 10.0), (20.0, 20.0))
BOX = ((10.0, 10.0), (20.0, 10.0), (20.0, 20.0), (10.0, 20.0))
STEPS = ((10.0, 10.0), (15.0, 10.0), (20.0, 10.0), (20.0, 15.0), (20.0, 20.0))


@pytest.mark.parametrize(
    ("d", "ring"),
    [
        ("M10 10 L20 10 L20 20 Z", TRIANGLE),
        ("M10 10 L20 10 L20 20 z", TRIANGLE),
        ("M10 10 H20 V20 H10 Z", BOX),
        ("M10 10 H20 V20 H10 V10", BOX),
        ("M10 10 20 10 20 20 Z", TRIANGLE),
        ("M10 10 20 10 20 20 z", TRIANGLE),
        ("M10 10 L20 10 20 20 10 20 Z", BOX),
        ("M10 10 H15 20 V15 20 Z", STEPS),
        ("M10 10 H15 H20 V15 V20 z", STEPS),
        ("M10 10 15 10 20 10 20 15 20 20", STEPS),
        ("M10 10 L20 10 M20 10 L20 20 L10 20 L10 10 L20 10", BOX[1:] + BOX[:1]),
    ],
)
def test_move_line_and_close_commands(d, ring):
    # Changed on 2026-11-16: the relative forms of these paths (m, l, h and v) were accepted
    # here and are refused now; they are listed in RELATIVE_PATHS below. Their absolute
    # twins, added here where they were missing, keep covering repeated arguments, H and V.
    assert rings_of(d) == (ring,)


def test_each_move_starts_a_new_ring():
    rings = rings_of("M10 10 L20 10 L20 20 Z M30 30 L40 30 L40 40 Z M35 35 L36 35 L36 36 z")

    assert rings == (
        TRIANGLE,
        ((30.0, 30.0), (40.0, 30.0), (40.0, 40.0)),
        ((35.0, 35.0), (36.0, 35.0), (36.0, 36.0)),
    )


def test_where_close_leaves_the_pen_no_longer_matters():
    # Changed on 2026-11-16. This test and the next one checked where a relative move after
    # z, or after an open subpath, lands: z put the pen back at (10, 10), so "m5 5" landed on
    # (15, 15). Only an absolute M may follow Z now, so the pen's place after Z changes
    # nothing. The relative files are refused (RELATIVE_PATHS below); the absolute move
    # lands where it says, whatever came before it.
    for d in (
        "M10 10 L20 10 L20 20 z M15 15 L25 15 L25 25 z",
        "M10 10 L20 10 L20 20 M15 15 L25 15 L25 25 z",
    ):
        assert rings_of(d)[1] == ((15.0, 15.0), (25.0, 15.0), (25.0, 25.0))


def test_quadratic_curve():
    # From (10,10) by (20,0) to (30,10). At t = 1/4, 1/2, 3/4 the curve is at
    # (15, 6.25), (20, 5), (25, 6.25). (Changed on 2026-11-16: the relative form
    # "M10 10 q10 -10 20 0 l-10 10 z" was read here too and is refused now.)
    (ring,) = rings_of("M10 10 Q20 0 30 10 L20 20 Z")

    assert ring[0] == (10.0, 10.0)
    assert ring[-1] == (20.0, 20.0)
    assert (30.0, 10.0) in ring
    assert passes_through(ring, (15.0, 6.25))
    assert passes_through(ring, (20.0, 5.0))
    assert passes_through(ring, (25.0, 6.25))
    assert min(y for _, y in ring) == pytest.approx(5.0, abs=0.01)


def test_cubic_curve():
    # From (10,20) by (10,10) and (30,10) to (30,20): the middle is (20, 12.5).
    # (Changed on 2026-11-16: the relative form "M10 20 c0 -10 20 -10 20 0 l-10 10 z" was
    # read here too and is refused now.)
    (ring,) = rings_of("M10 20 C10 10 30 10 30 20 L20 30 Z")

    assert ring[0] == (10.0, 20.0)
    assert ring[-1] == (20.0, 30.0)
    assert (30.0, 20.0) in ring
    assert passes_through(ring, (20.0, 12.5))
    assert min(y for _, y in ring) == pytest.approx(12.5, abs=0.01)


def test_cubic_curve_arguments_are_each_where_they_say():
    # Changed on 2026-11-16 from "M10 20 c10 -10 20 -10 30 0 l-15 15 z", which checked that
    # every relative argument counts from the curve's start, and is refused now. Absolute:
    # controls (20,10) and (30,10), end (40,20). The middle is
    # ((10 + 60 + 90 + 40) / 8, (20 + 30 + 30 + 20) / 8) = (25, 12.5).
    (ring,) = rings_of("M10 20 C20 10 30 10 40 20 L25 35 Z")

    assert (40.0, 20.0) in ring
    assert passes_through(ring, (25.0, 12.5))


@pytest.mark.parametrize(
    "d",
    [
        "M10 20 C10 10 20 10 20 20 C20 30 30 30 30 20 L20 40 Z",
        "M10 20 C10 10 20 10 20 20 20 30 30 30 30 20 L20 40 z",
    ],
    ids=["two C commands", "repeated C arguments, closed with z"],
)
def test_second_cubic_with_both_control_points_written_out(d):
    # Changed on 2026-11-16. This was test_smooth_cubic_mirrors_the_previous_cubic_control_point.
    # Profile version 1 has no smooth curves (rule 8), so its two S forms are refused now
    # (SMOOTH_PATHS below), and the curve the S drew is written out here as C. The first
    # curve ends at (20,20) with its second control point at (20,10); mirrored through
    # (20,20) that is (20,30), the first control point written here. With (30,30) and the
    # end (30,20), the middle is (25, 27.5). From (20,20) instead it would be (25, 23.75).
    (ring,) = rings_of(d)

    assert passes_through(ring, (15.0, 12.5))
    assert passes_through(ring, (25.0, 27.5))
    assert not passes_through(ring, (25.0, 23.75))


def test_cubic_whose_first_control_point_is_its_start():
    # Changed on 2026-11-16. This was
    # test_smooth_cubic_after_anything_but_a_cubic_starts_from_the_current_point, whose seven
    # S forms are refused now (SMOOTH_PATHS below). An S with no cubic before it took the
    # current point (20,20) as its first control point; written out, the middle is
    # (25, 23.75), and not (25, 27.5).
    (ring,) = rings_of("M10 20 L20 20 C20 20 30 30 30 20 L20 40 Z")

    assert passes_through(ring, (25.0, 23.75))
    assert not passes_through(ring, (25.0, 27.5))


def test_repeated_cubic_arguments_draw_one_curve_after_another():
    (ring,) = rings_of("M10 20 C10 10 20 10 20 20 20 30 30 30 30 20 L20 40 Z")

    assert passes_through(ring, (15.0, 12.5))
    assert passes_through(ring, (25.0, 27.5))


@pytest.mark.parametrize(
    "d",
    [
        "M10 10 Q15 0 20 10 Q25 20 30 10 L20 30 Z",
        "M10 10 Q15 0 20 10 25 20 30 10 L20 30 z",
    ],
    ids=["two Q commands", "repeated Q arguments, closed with z"],
)
def test_second_quadratic_with_its_control_point_written_out(d):
    # Changed on 2026-11-16. This was
    # test_smooth_quadratic_mirrors_the_previous_quadratic_control_point; its T form is refused
    # now (SMOOTH_PATHS below). The first curve's control point (15,0) mirrored through
    # (20,10) is (25,20), written out here. The second curve's middle is then (25, 15).
    (ring,) = rings_of(d)

    assert passes_through(ring, (15.0, 5.0))
    assert passes_through(ring, (25.0, 15.0))
    assert max(y for _, y in ring[:-1]) == pytest.approx(15.0, abs=0.01)


# Decided on 2026-11-16: profile version 1 has no smooth curves (rule 8). Each S and T takes
# its first control point from the curve before it, so in a long chain of them every step
# builds on the rounding of the step before. Chrome rounds each end point to single precision
# and the station does not: 60,000 T commands put the two 0.228 mm apart, so the preview the
# owner approves would not be what is burned. With C and Q no curve depends on arithmetic
# done on an earlier one. Each path here was read by the test named beside it (as the test
# was called then), or refused for the reason given; each is refused under rule 8 now. The
# tests above keep their C and Q twins.
SMOOTH_PATHS = {
    "M10 20 C10 10 20 10 20 20 S30 30 30 20 L20 40 Z": (
        "test_smooth_cubic_mirrors_the_previous_cubic_control_point"
    ),
    "M10 20 C10 10 20 10 20 20 S30 30 30 20 L20 40 z": (
        "test_smooth_cubic_mirrors_the_previous_cubic_control_point"
    ),
    "M10 20 L20 20 S30 30 30 20 L20 40 Z": "test_smooth_cubic_after_anything_but_a_cubic",
    "M10 20 H20 S30 30 30 20 L20 40 Z": "test_smooth_cubic_after_anything_but_a_cubic",
    "M20 20 S30 30 30 20 L20 40 Z": "test_smooth_cubic_after_anything_but_a_cubic",
    "M10 20 Q15 10 20 20 S30 30 30 20 L20 40 Z": "test_smooth_cubic_after_anything_but_a_cubic",
    "M10 20 Q15 10 20 20 T20 20 S30 30 30 20 L20 40 Z": (
        "test_smooth_cubic_after_anything_but_a_cubic"
    ),
    "M20 10 V20 S30 30 30 20 L20 40 Z": "test_smooth_cubic_after_anything_but_a_cubic",
    "M10 20 L15 20 20 20 S30 30 30 20 L20 40 Z": "test_smooth_cubic_after_anything_but_a_cubic",
    "M10 20 C10 10 20 10 20 20 M20 20 S30 30 30 20 L20 40 Z": (
        "test_new_subpath_forgets_the_control_point_of_the_curve_before_it"
    ),
    "M10 20 C10 10 20 10 20 20 Z M20 20 S30 30 30 20 L20 40 Z": (
        "test_new_subpath_forgets_the_control_point_of_the_curve_before_it"
    ),
    "M10 20 C10 10 20 10 20 20 z M20 20 S30 30 30 20 L20 40 z": (
        "test_new_subpath_forgets_the_control_point_of_the_curve_before_it"
    ),
    "M10 10 Q15 0 20 10 M20 10 T30 10 L20 30 Z": (
        "test_new_subpath_forgets_the_control_point_of_the_quadratic_before_it"
    ),
    "M10 10 Q15 0 20 10 z M20 10 T30 10 L20 30 z": (
        "test_new_subpath_forgets_the_control_point_of_the_quadratic_before_it"
    ),
    "M10 20 C10 10 20 10 20 20 S30 30 30 20 40 10 40 20 L25 45 Z": (
        "test_repeated_smooth_cubic_mirrors_the_one_before_it"
    ),
    "M10 10 Q15 0 20 10 T30 10 L20 30 Z": (
        "test_smooth_quadratic_mirrors_the_previous_quadratic_control_point"
    ),
    "M10 10 Q15 0 20 10 T30 10 40 10 L25 40 Z": (
        "test_repeated_smooth_quadratic_mirrors_the_mirrored_point"
    ),
    "M10 10 L20 10 T30 10 L20 30 Z": "test_smooth_quadratic_after_anything_but_a_quadratic",
    "M20 10 T30 10 L20 30 Z": "test_smooth_quadratic_after_anything_but_a_quadratic",
    "M10 10 C10 0 20 0 20 10 T30 10 L20 30 Z": (
        "test_smooth_quadratic_after_anything_but_a_quadratic"
    ),
    "M0 10 C0 0 10 0 10 10 S20 20 20 10 T30 10 L20 30 Z": (
        "test_smooth_quadratic_after_anything_but_a_quadratic"
    ),
    "M10 10 H20 T30 10 L20 30 Z": "test_smooth_quadratic_after_anything_but_a_quadratic",
    "M20 10 V10 T30 10 L20 30 Z": "test_smooth_quadratic_after_anything_but_a_quadratic",
    "M10 10 L20 10 L20 20 Z M10 10 L20 10 L15 20 S2 2 20 20": (
        "test_every_allowed_command_letter_is_accepted"
    ),
    "M10 10 L20 10 L20 20 Z M10 10 L20 10 L15 20 T20 20": (
        "test_every_allowed_command_letter_is_accepted"
    ),
    "M78 52 Q70 52 60 52 T40 52 L50 40 Z": "test_curve_drawn_along_the_edge_of_the_window",
    "M10 10 S20 20 30 Z": "refused under rule 9 for a missing number",
    "M10 10 T20 Z": "refused under rule 9 for a missing number",
    "T10 10 L20 20 Z": "refused under rule 10 for not starting with a move",
    "S10 10 20 20 Z": "refused under rule 10 for not starting with a move",
    "M10 10 L20 10 L20 20 Z T30 30": "refused under rule 10 for drawing after Z",
    "M10 10 L20 10 L20 20 Z S1 1 2 2": "refused under rule 10 for drawing after Z",
    "M40 30 Q45 20 50 30 T1.999 20 Z": "refused under rule 11 for a point outside the window",
    "M20 20 T30 30 T25 25": "refused because it has nothing to engrave",
    "M10 10 C20 13 30 16 40 19 S25 14.5 13 10.9 Z": "refused because it has nothing to engrave",
}


@pytest.mark.parametrize("d", SMOOTH_PATHS)
def test_smooth_paths_that_were_read_are_refused(d):
    assert_rejected(one_path(d), 8, FAR)
    assert_rejected(one_path(d), 8)


@pytest.mark.parametrize(
    "d",
    [
        "M10 10 A5 5 0 0 1 20 20 L10 20 Z",
        "M10 10 a5 5 0 0 1 10 10 L10 20 Z",
        "M10 10 L20 10 A5 5 0 0 1 20 20 Z",
    ],
)
def test_arc_commands_are_rejected(d):
    with pytest.raises(ArtworkError, match=r"arc.*engraving profile rule 8\)"):
        parse_profile_svg(one_path(d), FAR)


@pytest.mark.parametrize(
    "d",
    [
        "M10 10 B20 10 L20 20 Z",
        "M10 10 L20 10 R20 20 Z",
        "X10 10 L20 10 L20 20 Z",
        "M10 10 L20 10 L20 20 Z e",
        "M10 10 L20 10 L20 20 Z 5 5",
        "10 10 L20 10 L20 20 Z",
        "-10 10 L20 10 L20 20 Z",
        "M10 10 L20 10 L20 20 Z .",
        "M10 10 L20 10 L20 20 Z;",
        "M10 10 L20 10 L20 20 Z M30 30 L40 30 L40 40 #",
        "M10 10 L20 10 L20 20 Z foo",
        "M10 10 L20 10 L20 20 Z !",
        "M10 10 L20 10 L20 20 Z (",
        "M10 10 L20 10 L20 20 Z\x7f",
        "M10 10 &#383; 20 20 30 30 Z",
        "&#65325;10 10 L20 10 L20 20 Z",
        "&#65357;10 10 L20 10 L20 20 Z",
        "M10 10 L20 10 L20 20 &#8490;",
        "M10 10 L20 10 L20 20 Z&#160;",
        "M10 10 L20 10 L20 20 Z&#133;",
        "M10 10 L20 10 L20 20 Z&#8232;",
        "M10 10 L20 10 L20 20 Z&#12288;",
        "M10 10 L20 10 L20 20 Z&#65279;",
    ],
)
def test_anything_that_is_not_an_allowed_command_is_rejected(d):
    # The file is ASCII, but a character reference can still put any character into path
    # data. &#383; is LATIN SMALL LETTER LONG S, which Python upper-cases to "S"; it is not
    # the command s. &#65325; is a full-width M and &#8490; is the kelvin sign. &#160;,
    # &#133;, &#8232; and &#12288; are spaces to Python's str.isspace() but not to SVG.
    assert_rejected(one_path(d), 8, FAR)


COMMAND_ARGUMENTS = {"H": "20", "V": "20", "C": "1 1 2 2 20 20", "S": "2 2 20 20", "Q": "1 1 20 20"}


def after_a_triangle(letter: str) -> str:
    """A triangle, then a second subpath that ends with ``letter`` and its numbers."""
    arguments = COMMAND_ARGUMENTS.get(letter.upper(), "" if letter in "Zz" else "20 20")
    return f"M10 10 L20 10 L20 20 Z M10 10 L20 10 L15 20 {letter}{arguments}"


@pytest.mark.parametrize("letter", "MLHVCQZz")
def test_every_allowed_command_letter_is_accepted(letter):
    # Changed on 2026-11-16 from "MmLlHhVvCcSsQqTtZz": profile version 1 allows absolute
    # commands only. z still means the same as Z. The lowercase letters are refused below.
    # Changed again on 2026-11-16 from "MLHVCSQTZz": profile version 1 has no smooth curves,
    # so S and T are refused below too (and their two files are in SMOOTH_PATHS above).
    assert rings_of(after_a_triangle(letter))[0] == TRIANGLE


RELATIVE_LETTERS = "mlhvcsqt"


@pytest.mark.parametrize("letter", "mlhvcq")
def test_every_relative_command_letter_is_refused(letter):
    # Decided on 2026-11-16. Chrome turns relative steps into coordinates in single
    # precision, the station in double. One step is harmless, but 150,000 tiny ones end
    # 0.57 mm apart: the browser's preview, which the owner approves, would not show what
    # the station burns. With absolute commands each coordinate is read on its own.
    # Changed on 2026-11-16: s and t were here too, told to write S and T instead. S and T
    # are refused now as well, so s and t have their own sentence (the test after next).
    with pytest.raises(ArtworkError) as refused:
        parse_profile_svg(one_path(after_a_triangle(letter)), FAR)

    message = str(refused.value)
    assert message.endswith("(engraving profile rule 8).")
    assert f"relative command {letter};" in message
    assert f"write it as {letter.upper()} " in message


SMOOTH_LETTERS = {
    "S": "C with both of its control points",
    "T": "Q with its control point",
}


@pytest.mark.parametrize("letter", SMOOTH_LETTERS)
def test_every_smooth_command_letter_is_refused_in_one_sentence_that_says_what_to_write(letter):
    # Decided on 2026-11-16 (see SMOOTH_PATHS above): profile version 1 has no smooth curves.
    with pytest.raises(ArtworkError) as refused:
        parse_profile_svg(one_path(after_a_triangle(letter)), FAR)

    assert str(refused.value) == (
        f"A path has the smooth curve command {letter}; write the curve as "
        f"{SMOOTH_LETTERS[letter]} (engraving profile rule 8)."
    )


@pytest.mark.parametrize("letter", "st")
def test_every_relative_smooth_command_letter_is_refused_in_one_sentence(letter):
    with pytest.raises(ArtworkError) as refused:
        parse_profile_svg(one_path(after_a_triangle(letter)), FAR)

    assert str(refused.value) == (
        f"A path has the relative smooth curve command {letter}; write the curve as "
        f"{SMOOTH_LETTERS[letter.upper()]}, in absolute coordinates (engraving profile rule 8)."
    )


@pytest.mark.parametrize("letter", RELATIVE_LETTERS + "ST")
def test_a_relative_or_smooth_command_is_refused_wherever_it_stands(letter):
    # Before anything else, after a close, at the very end, and with numbers too long for
    # rule 9: the letter itself is refused first. (S and T added on 2026-11-16.)
    numbers = COMMAND_ARGUMENTS.get(letter.upper(), "20 20")
    for d in (
        f"{letter}{numbers} L20 10 L20 20 Z",
        f"M10 10 L20 10 L20 20 Z {letter}{numbers}",
        f"M10 10 L20 10 L20 20 {letter}",
        f"M10 10 L20 10 L20 20 {letter}12345678",
        f"M10 10 L20 10 L20 20 Z &#{ord(letter)};{numbers}",
    ):
        assert_rejected(one_path(d), 8, FAR)


@pytest.mark.parametrize(
    "letter", sorted(set(map(chr, range(0x21, 0x7F))) - set("MLHVCQZzAa0123456789+-.,"))
)
def test_every_other_ascii_character_in_place_of_a_command_is_rejected(letter):
    # Changed on 2026-11-16: the relative letters m l h v c s q t were left out of this test,
    # because they were allowed. They are refused now, so they are in it. S and T were left
    # out too until profile version 1 dropped smooth curves later that day.
    reference = f"&#{ord(letter)};"

    assert_rejected(one_path(f"M10 10 L20 10 L20 20 Z {reference}10 10"), 8, FAR)
    assert_rejected(one_path(f"M10 10 L20 10 L20 20 {reference}"), 8, FAR)
    assert_rejected(one_path(f"{reference}10 10 L20 10 L20 20 Z"), 8, FAR)


# Changed on 2026-11-16. Each of these was accepted, and read as the shape the test expected,
# by the test whose name (as it is now, sometimes shortened) stands beside it. Profile
# version 1 allows absolute commands only (rule 8), so each is refused now. The tests named
# keep the absolute twins, which still cover repeated arguments, H and V, smooth curves and
# the number forms.
RELATIVE_PATHS = {
    "m10 10 l10 0 l0 10 z": "test_move_line_and_close_commands",
    "M10 10 l10 0 L20 20 Z": "test_move_line_and_close_commands",
    "M10 10 h10 v10 h-10 z": "test_move_line_and_close_commands",
    "M10 10 H20 v10 h-10 V10": "test_move_line_and_close_commands",
    "m10 10 10 0 0 10 z": "test_move_line_and_close_commands",
    "M10 10 l10 0 0 10 -10 0 z": "test_move_line_and_close_commands",
    "M10 10 h5 5 v5 5 z": "test_move_line_and_close_commands",
    "M10 10 H15 h5 V15 v5 z": "test_move_line_and_close_commands",
    "m10 10 5 0 5 0 0 5 0 5": "test_move_line_and_close_commands",
    "M10 10 L20 10 L20 20 Z M30 30 L40 30 L40 40 Z m5 5 l1 0 l0 1 z": (
        "test_each_move_starts_a_new_ring"
    ),
    "M10 10 L20 10 L20 20 z m5 5 l10 0 l0 10 z": "test_where_close_leaves_the_pen",
    "M10 10 L20 10 L20 20 m5 5 l10 0 l0 10 z": "test_where_close_leaves_the_pen",
    "M10 10 q10 -10 20 0 l-10 10 z": "test_quadratic_curve",
    "M10 20 c0 -10 20 -10 20 0 l-10 10 z": "test_cubic_curve",
    "M10 20 c10 -10 20 -10 30 0 l-15 15 z": "test_cubic_curve_arguments_are_each_where_they_say",
    "M10 20 c0 -10 10 -10 10 0 s10 10 10 0 l-10 20 z": (
        "test_smooth_cubic_mirrors_the_previous_cubic_control_point"
    ),
    "M10 20 C10 10 20 10 20 20 s10 10 10 0 L20 40 Z": (
        "test_smooth_cubic_mirrors_the_previous_cubic_control_point"
    ),
    "M10 20 l10 0 s10 10 10 0 l-10 20 z": "test_smooth_cubic_after_anything_but_a_cubic",
    "m20 20 s10 10 10 0 l-10 20 z": "test_smooth_cubic_after_anything_but_a_cubic",
    "M10 20 C10 10 20 10 20 20 z m10 0 s10 10 10 0 l-10 20 z": (
        "test_new_subpath_forgets_the_control_point_of_the_curve_before_it"
    ),
    "M10 20 C10 10 20 10 20 20 m0 0 s10 10 10 0 l-10 20 z": (
        "test_new_subpath_forgets_the_control_point_of_the_curve_before_it"
    ),
    "M10 10 Q15 0 20 10 z m10 0 t10 0 l-10 20 z": (
        "test_new_subpath_forgets_the_control_point_of_the_quadratic_before_it"
    ),
    "M10 10 q5 -10 10 0 t10 0 l-10 20 z": (
        "test_smooth_quadratic_mirrors_the_previous_quadratic_control_point"
    ),
    "M10 10 l10 0 t10 0 l-10 20 z": "test_smooth_quadratic_after_anything_but_a_quadratic",
    "m20 10 t10 0 l-10 20 z": "test_smooth_quadratic_after_anything_but_a_quadratic",
    "M10 10 l0 0 h10 h0 v10 v0 C20 20 20 20 20 20 z": (
        "test_ring_never_repeats_its_first_point_or_any_point_twice_in_a_row"
    ),
}


@pytest.mark.parametrize("d", RELATIVE_PATHS)
def test_relative_paths_that_were_accepted_are_refused(d):
    assert_rejected(one_path(d), 8, FAR)


def tiny_steps(times: int) -> str:
    """``times`` relative steps of 38e-7 mm along x: each one under half the step Chrome's
    single-precision numbers can take near x = 70, so Chrome drops every one of them."""
    return "h" + " 38e-7" * times


def test_the_hidden_sliver_is_refused():
    # The first attack found on 2026-11-16, here with 300 steps instead of 150,000. With
    # 150,000 steps (900,187 bytes) all three checkers accepted it, the station would burn a
    # triangle 0.57 mm wide and 20 mm tall at x = 70, and Chrome drew nothing there at all.
    assert_rejected(one_path(f"M70 20 {tiny_steps(300)} v20 z"), 8)
    # The same triangle written with absolute commands is accepted: each coordinate is read
    # on its own, so no steps add up.
    assert rings_of("M70 20 H70.57 V40 z", ProfileLimits()) == (
        ((70.0, 20.0), (70.57, 20.0), (70.57, 40.0)),
    )


def test_the_shifted_square_is_refused():
    # The second attack, with 300 steps instead of 150,000: the station read the square at
    # x 70.57 to 75.57, and Chrome drew it at x 70 to 75. Everything drawn relative after the
    # steps was 0.57 mm off.
    assert_rejected(one_path(f"M70 20 {tiny_steps(300)} m0 5 h5 v5 h-5 z"), 8)


# ---------------------------------------------------------------- rule 9: numbers
#
# Changed on 2026-11-16 (third time): every number in path data is a plain decimal on a
# 0.001 mm grid: an optional minus sign, 1 to 3 digits, and optionally a decimal point and
# 1 to 3 digits. No plus sign, no exponent, no point without a digit on each side. Two
# numbers have white space or a comma between them; a minus sign or a second point never
# separates them. Why: Chrome keeps coordinates in single precision, about seven
# significant digits. Near x = 70 one step is 0.0000076 mm, so two numbers closer than
# that are one number to it, and a thin triangle between them (a "needle") has no area in
# the preview while the station, in double precision, burns it. On the grid two different
# coordinates are at least 0.001 mm apart, more than a hundred such steps on the face.
# Chrome 157 read every value from -999.999 to 999.999 in its plain form, each within 2
# single-precision steps of its exact value and all in order, none two alike; and every
# way of writing the numbers below the same as the plain form (checked 2026-11-16).
#
# Until then rule 9 allowed 7 digits before the point and 12 after it, a sign, an exponent
# from -12 to 12, and numbers run together as SVG allows ("10-5", "1.5.5"). The forms that
# test_number_forms_svg_allows accepted are refused now, each with a twin on the grid.


@pytest.mark.parametrize(
    ("d", "first_points"),
    [
        ("M1 0.5 L-0.5 2 L3 3 Z", ((1.0, 0.5), (-0.5, 2.0), (3.0, 3.0))),
        ("M007 08.50 L20 08 L20 20 Z", ((7.0, 8.5), (20.0, 8.0), (20.0, 20.0))),
        ("M0.1 0.2 L0.300 5 L7 7 Z", ((0.1, 0.2), (0.3, 5.0), (7.0, 7.0))),
        ("M-10 -5L-20 -5L-20 5Z", ((-10.0, -5.0), (-20.0, -5.0), (-20.0, 5.0))),
        ("M10,-5 L20 , -5 L20,5Z", ((10.0, -5.0), (20.0, -5.0), (20.0, 5.0))),
        (
            "M0.001 0.002 L999.999 0.002 L999.999 -999.999",
            ((0.001, 0.002), (999.999, 0.002), (999.999, -999.999)),
        ),
        ("M000.000 1 L2 2 L3 0", ((0.0, 1.0), (2.0, 2.0), (3.0, 0.0))),
        ("M-0 0 L10 -0.000 L10 10 Z", ((0.0, 0.0), (10.0, 0.0), (10.0, 10.0))),
        ("M1 2L3 4L5 0Z", ((1.0, 2.0), (3.0, 4.0), (5.0, 0.0))),
    ],
)
def test_number_forms_rule_9_accepts(d, first_points):
    assert rings_of(d) == (first_points,)


def spellings(thousandths: int) -> list[str]:
    """Every way rule 9 lets this many thousandths be written: up to 3 digits before the
    point, leading zeros counted, and up to 3 after it, trailing zeros counted."""
    sign = "-" if thousandths < 0 else ""
    whole, fraction = divmod(abs(thousandths), 1000)
    decimals = f"{fraction:03d}".rstrip("0")
    wholes = [str(whole).rjust(width, "0") for width in range(len(str(whole)), 4)]
    if decimals:
        points = ["." + decimals.ljust(width, "0") for width in range(len(decimals), 4)]
    else:
        points = ["", ".0", ".00", ".000"]
    return [sign + w + p for w in wholes for p in points]


def test_every_value_on_the_grid_is_read_exactly():
    # Every value on the face, 0 to 80 mm, in its plain spelling, and every 97th value from
    # -999.999 to 999.999 in every spelling: each is read as the double nearest to it, which
    # is what Python's float() gives. Read through the module's path reader, as parse does.
    texts = [format(value / 1000, ".3f").rstrip("0").rstrip(".") for value in range(80_001)]
    texts += [text for value in range(-999_999, 1_000_000, 97) for text in spellings(value)]
    steps = profile._read_path_data("M0 0 " + " ".join(f"L{text} 0" for text in texts))

    assert [x for _kind, ((x, _y),) in steps[1:]] == [float(text) for text in texts]
    assert all(
        float(text) == value / 1000
        for value in range(-999_999, 1_000_000, 97)
        for text in spellings(value)
    )


@pytest.mark.parametrize(
    ("refused", "twin"),
    [
        # An exponent. Each of these was accepted until 2026-11-16 (number forms SVG allows).
        ("1e1", "10"),
        ("1E2", "100"),
        ("1e+1", "10"),
        ("5e-1", "0.5"),
        ("-1.5e-1", "-0.15"),
        ("2.5E+1", "25"),
        ("1e0", "1"),
        ("3e00", "3"),
        ("4e-0", "4"),
        ("1000000e-6", "1"),
        ("1e-3", "0.001"),
        ("2e-12", "0"),
        ("1e012", "999.999"),
        ("0.000000000001e-12", "0"),
        # A plus sign.
        ("+7", "7"),
        ("+0.5", "0.5"),
        ("+0", "0"),
        # A decimal point without a digit before or after it.
        (".5", "0.5"),
        ("-.5", "-0.5"),
        (".999", "0.999"),
        ("20.", "20"),
        # More than 3 digits after the point: finer than the grid.
        ("0.300000000000", "0.3"),
        ("10.000000000001", "10"),
        ("0.0001", "0"),
        ("0.0005", "0.001"),
        ("12.3456", "12.346"),
        ("69.9999962", "70"),
        ("70.0000038", "70"),
        ("7.1000", "7.100"),
        ("-0.0000", "-0.000"),
        # More than 3 digits before the point, leading zeros counted.
        ("0000020", "020"),
        ("0001", "001"),
        ("1000", "999.999"),
        ("9999999.999999999999", "999.999"),
    ],
)
def test_numbers_off_the_grid_are_refused_and_their_twins_accepted(refused, twin):
    # The number as an end point's x, as an end point's y, and as a control point. The
    # shapes are chosen so that no twin puts their points on one line.
    for d, where in (
        ("M{} 10 L21 10 L20 20 Z", lambda ring: ring[0][0]),
        ("M10 10 L20 15 L25 {}", lambda ring: ring[2][1]),
        ("M10 10 C20 {} 30 35 40 40 Z", None),
    ):
        assert_rejected(one_path(d.format(refused)), 9, FAR)
        (ring,) = rings_of(d.format(twin))
        if where is not None:
            assert where(ring) == float(twin)


@pytest.mark.parametrize(
    ("refused", "twin"),
    [
        # A minus sign, a plus sign or a second point doing duty as a separator. SVG and
        # Chrome read each of these as two numbers ("10-5" is 10 and -5), and so did this
        # module until 2026-11-16 (number forms SVG allows). Rule 9 asks for white space or
        # a comma, so a number always ends where its digits end.
        ("M10-5 L20-5 L20 5 Z", "M10 -5 L20 -5 L20 5 Z"),
        ("M10+5 L20+5 L20 15 Z", "M10 5 L20 5 L20 15 Z"),
        ("M-10-5L-20-5L-20+5Z", "M-10 -5L-20 -5L-20 5Z"),
        ("M1.5.5 L10 0 L10 10 Z", "M1.5 0.5 L10 0 L10 10 Z"),
        ("M0.5.5 L10.5.5 L10 10 Z", "M0.5 0.5 L10.5 0.5 L10 10 Z"),
        ("M0.5 0.5 L0.5 9 9-3", "M0.5 0.5 L0.5 9 9 -3"),
        ("M10 10 L20 10-20 20 Z", "M10 10 L20 10 -20 20 Z"),
        ("M10 10 C20 20-30 30 40 40 Z", "M10 10 C20 20 -30 30 40 40 Z"),
        ("M10 10 L20 10 L20 20-0 0 Z", "M10 10 L20 10 L20 20 -0 0 Z"),
    ],
)
def test_two_numbers_need_white_space_or_a_comma_between_them(refused, twin):
    with pytest.raises(ArtworkError, match=r"engraving profile rule 9\)") as caught:
        parse_profile_svg(one_path(refused), FAR)

    assert "put a space or a comma between them" in str(caught.value)
    assert rings_of(twin)


@pytest.mark.parametrize(
    "number",
    [
        "-999.999",
        "999.999",
        "000.001",
        "-000.000",
        "-0",
        "0.5",
        "078.250",
    ],
)
def test_the_longest_and_smallest_numbers_rule_9_allows_are_read_exactly(number):
    # Changed on 2026-11-16 (third time): these were 7 digits, 12 decimals and exponents
    # of -12 and 12 ("9999999.999999999999e12" and the like), refused now.
    (ring,) = rings_of(f"M0 0 L1 0 L{number} 1 L0 2 Z")

    assert ring[2] == (float(number), 1.0)


@pytest.mark.parametrize(
    "number",
    [
        "12345678",
        "00000000",
        "00000001.5",
        "1.1234567890123",
        ".1234567890123",
        "9999999.9999999999999",
        "0.30000000000000004",
        "10.0000000000000000000000000000001",
        "100000000000000000000e-20",
        "1e13",
        "1e-13",
        "1e+013",
        "1e0013",
        "1e" + "0" * 40 + "13",
        "5e-324",
        "1e-400",
        "1e38",
        "5" + "0" * 38 + "e-37",
        # Added on 2026-11-16 (third time): accepted until then.
        "1234",
        "0000",
        "1.2345",
        "0.0001",
        "1e1",
        "1e0",
        "1e012",
        "+1",
        "+0",
        ".5",
        "-.5",
        "-0.0000",
        "69.9999962",
        "0.300000000000",
        "9999999.999999999999",
    ],
)
def test_numbers_outside_rule_9s_form_are_refused(number):
    # Each is a number in SVG's grammar, and Chrome reads most of them. Rule 9 is narrower
    # on purpose: a number is accepted only on the grid, in a form every reader reads alike.
    for d in (
        f"M{number} 10 L20 10 L20 20 Z",
        f"M10 10 L20 10 L20 {number}",
        f"M10 10 C20 {number} 30 30 40 40 Z",
    ):
        assert_rejected(one_path(d), 9, FAR)


@pytest.mark.parametrize(
    ("number", "words"),
    [
        # Changed on 2026-11-16 (third time) from "more than 7 digits" and "more than 12
        # digits", and from "exponent outside -12 to 12": rule 9 allows 3 and 3, and no
        # exponent at all.
        ("12345678", "more than 3 digits before the decimal point"),
        ("1234", "more than 3 digits before the decimal point"),
        ("0020", "more than 3 digits before the decimal point"),
        ("1.1234567890123", "more than 3 digits after the decimal point"),
        ("1.2345", "more than 3 digits after the decimal point"),
        ("1e13", "an exponent"),
        ("1e-13", "an exponent"),
        ("1e1", "an exponent"),
        ("6e", "an exponent"),
        ("6e+", "an exponent"),
        ("+5", "a plus sign"),
        (".5", "starts with a decimal point"),
        ("-.5", "starts with a decimal point"),
        ("20.", "ends in a decimal point"),
        ("20.e5", "ends in a decimal point"),
        ("20..5", "ends in a decimal point"),
        ("20-5", "put a space or a comma between them"),
        ("1.5.5", "put a space or a comma between them"),
        ("20+5", "put a space or a comma between them"),
    ],
)
def test_a_refused_number_is_named_for_what_is_wrong_with_it(number, words):
    # Chrome stops drawing a path at "20." (checked 2026-11-16), so the message says how to
    # write it instead.
    with pytest.raises(ArtworkError, match=r"engraving profile rule 9\)") as refused:
        parse_profile_svg(one_path(f"M10 10 L{number} 10 L20 20 Z"), FAR)

    assert words in str(refused.value)


@pytest.mark.parametrize(
    "d",
    [
        "M10,10 L20,10 L20,20 Z",
        "M10 , 10 L20 ,10 L20, 20 Z",
        "M10,10L20,10,20,20z",
        "M10 10L20 10L20 20Z",
        "M10 10L20 10 20,20Z",
        "  M10 10 L20 10 L20 20 Z  ",
        "M 10 10 L 20 10 L 20 20 Z",
        "M10&#9;10&#10;L20&#13;&#10;10 L&#9;&#9;20 20&#10;Z&#10;",
        "M10\n10\tL20 10\n\n\nL20 20 Z",
        "M10,&#10;10 L20&#10;,10 L20 20 Z",
        "M10 10 20,10,20 20",
    ],
)
def test_commas_and_white_space_between_numbers(d):
    assert rings_of(d) == (TRIANGLE,)


@pytest.mark.parametrize(
    "d",
    [
        "M10,,10 L20 10 L20 20 Z",
        "M,10 10 L20 10 L20 20 Z",
        "M10 10, L20 10 L20 20 Z",
        "M10 10 L20 10 L20 20, Z",
        "M10 10 L20 10 L20 20,",
        "M10 10 L,20 10 L20 20 Z",
        "M10 ,, 10 L20 10 L20 20 Z",
        "M10 10 L20 10 , , 20 20 Z",
        "M10 10 L20 10 L20 20 Z,",
        "M10 10 L20 10 L20 20 Z ,",
        ",M10 10 L20 10 L20 20 Z",
        " , M10 10 L20 10 L20 20 Z",
        "M10 10 L20 10 L20 20 Z , M30 30",
        ",",
    ],
)
def test_misplaced_commas_are_rejected(d):
    assert_rejected(one_path(d), 9, FAR)


@pytest.mark.parametrize(
    "d",
    [
        "M10 L20 10 L20 20 Z",
        "M L20 10 L20 20 Z",
        "M",
        "M10 10 L20 10 L20 Z",
        "M10 10 L20 10 30 Z",
        "M10 10 20 10 20 Z",
        "M10 10 H Z",
        "M10 10 V",
        "M10 10 C20 20 30 30 Z",
        "M10 10 C20 20 30 30 40 40 50 Z",
        "M10 10 Q20 20 30 Z",
        "M10 10 Q20 20 30 30 40 Z",
    ],
)
def test_command_with_too_few_numbers_is_rejected(d):
    # Changed on 2026-11-16: "M10 10 S20 20 30 Z" and "M10 10 T20 Z" were here. S and T are
    # refused under rule 8 now, before their numbers are read (SMOOTH_PATHS above); C and Q
    # still cover a curve that lacks a number.
    assert_rejected(one_path(d), 9, FAR)


@pytest.mark.parametrize(
    "number",
    [
        "NaN",
        "nan",
        "inf",
        "-inf",
        "Infinity",
        "-Infinity",
        "1e999",
        "-1e999",
        "1e",
        "1e+",
        "1e-",
        "e5",
        "1.",
        "-1.",
        ".",
        "-",
        "+",
        "--5",
        "+-5",
        "-+5",
        "0x10",
        "1_000",
        "1,000,",
        "1d5",
        "5f",
        "5mm",
        "5%",
        "1/2",
        "(5)",
        "'5'",
        "&#1633;&#1632;",
        "&#65297;&#65296;",
        "&#8722;5",
        "5&#160;",
        "&#178;",
        "&#189;",
        "1&#8239;000",
        "1e5.",
        "1..5",
        "1.e5",
        ".e5",
        "1e5e2",
        "1e 5",
        "1 e5",
        "1 000",
        "0b1",
        "0o7",
        "0x1p3",
        "1j",
        "1L",
        "1__0",
        "_1",
        "#5",
        "$5",
    ],
)
def test_text_that_is_not_a_finite_svg_number_is_rejected(number):
    # &#1633;&#1632; is ten in Arabic-Indic digits and &#65297;&#65296; is ten in
    # full-width digits; Python's float() reads both. &#8722; is a typographic minus sign,
    # &#178; a superscript two, &#189; one half and &#8239; a narrow no-break space.
    for d in (
        f"M{number} 10 L20 10 L20 20 Z",
        f"M10 {number} L20 10 L20 20 Z",
        f"M10 10 L20 10 L{number} 20 Z",
        f"M10 10 L20 10 L20 {number}",
    ):
        with pytest.raises(ArtworkError, match=r"engraving profile rule [89]\)"):
            parse_profile_svg(one_path(d), FAR)


@pytest.mark.parametrize("number", ["NaN", "nan", "inf", "Infinity", "1e999", "-1e999", "1e400"])
def test_nan_and_infinity_are_named_as_broken_numbers(number):
    assert_rejected(one_path(f"M{number} 10 L20 10 L20 20 Z"), 9, FAR)
    assert_rejected(one_path(f"M10 10 L20 {number} L20 20 Z"), 9, FAR)
    assert_rejected(one_path(f"M10 10 C20 {number} 30 30 40 40 Z"), 9, FAR)


def test_steps_that_would_overflow_are_rejected():
    # Each number is finite, but their sum is not. Changed on 2026-11-16: rule 8 refuses
    # relative commands now, so no steps are added up at all; the relative file is refused
    # under rule 8, and its numbers (an exponent of 308) would be refused under rule 9.
    huge = ProfileLimits(engrave_window_mm=(-math.inf, -math.inf, math.inf, math.inf))

    assert_rejected(one_path("M1e308 0 l1e308 0 l0 1e308 z"), 9, huge)
    assert_rejected(one_path("M10 10 l1e308 0 l0 1e308 z"), 8, huge)


# ---------------------------------------------------------------- rule 10: subpaths


@pytest.mark.parametrize(
    "d",
    [
        "L10 10 L20 10 L20 20 Z",
        "H10 V10 L20 20 Z",
        "C10 10 20 20 30 30 Z",
        "Q10 10 20 20 Z",
        "Z",
        "z M10 10 L20 10 L20 20 Z",
        "V10 M10 10 L20 10 L20 20 Z",
        "H0 M10 10 L20 10 L20 20 Z",
        "  L0 0",
        "M10 10 L20 10 L20 20 Z z",
        "M10 10 L20 10 L20 20 Z Q1 1 2 2",
        "M10 10 L20 10 L20 20 Z V5",
        "M10 10 Z L20 10 L20 20",
        "M10 10 L20 10 L20 20 Z L30 30 L40 30 Z",
        "M10 10 L20 10 L20 20 Z Z",
        "M10 10 L20 10 L20 20 Z H30",
        "M10 10 L20 10 L20 20 Z C1 1 2 2 3 3",
        "M10 10 L20 10 L20 20 z L5 5",
    ],
)
def test_drawing_without_a_move_is_rejected(d):
    # Changed on 2026-11-16: five cases here were relative (l, h, l, v and l after z). Their
    # letters are refused under rule 8 now, before rule 10 is reached, so they are written
    # here in capitals and the relative forms are in
    # test_a_relative_or_smooth_command_is_refused_wherever_it_stands.
    # Changed again on 2026-11-16: four cases started with S or T, or drew one after Z. Those
    # letters are refused under rule 8 now (SMOOTH_PATHS above); C, Q, L, H and V still cover
    # drawing without a move.
    assert_rejected(one_path(d), 10, FAR)


def test_subpath_left_open_is_closed_as_svg_does_when_filling():
    assert rings_of("M10 10 L20 10 L20 20") == rings_of("M10 10 L20 10 L20 20 Z") == (TRIANGLE,)
    assert rings_of("M10 10 L20 10 L20 20 M30 30 L40 30 L40 40") == (
        TRIANGLE,
        ((30.0, 30.0), (40.0, 30.0), (40.0, 40.0)),
    )


def test_ring_never_repeats_its_first_point_or_any_point_twice_in_a_row():
    assert rings_of("M10 10 L20 10 L20 20 L10 10 Z") == (TRIANGLE,)
    assert rings_of("M10 10 L20 10 L20 20 L10 10") == (TRIANGLE,)
    assert rings_of("M10 10 L10 10 L20 10 L20 10 L20 20 L20 20 L10 10 L10 10 Z") == (TRIANGLE,)
    # Changed on 2026-11-16 from "M10 10 l0 0 h10 h0 v10 v0 C20 20 20 20 20 20 z", which is
    # refused now (RELATIVE_PATHS above). This is its absolute twin.
    assert rings_of("M10 10 L10 10 H20 H20 V20 V20 C20 20 20 20 20 20 z") == (TRIANGLE,)


# ------------------------------------------------------- rule 11: the engrave window


def test_points_exactly_on_the_edge_of_the_window_are_accepted():
    (ring,) = rings_of("M2 9 L78 9 L78 52 L2 52 Z", ProfileLimits())

    assert ring == ((2.0, 9.0), (78.0, 9.0), (78.0, 52.0), (2.0, 52.0))


def test_the_window_is_checked_exactly_on_the_doubles_the_numbers_become():
    """Pinned by the fixer while the profile document has no ruling (PROFILE-ATTACK-5).

    Coordinates are IEEE doubles and relative steps are added left to right, as the
    backend's checker does too. 200 steps of 0.01 from x = 76 reach 78 in decimal but
    78.00000000000102 in doubles, which is outside; 78.0000000000000001 reads as 78.0,
    which is inside. Both are about 1e-12 mm from the decimal value, nothing on metal.
    This test makes sure a change here is made on purpose, in both checkers at once.

    Changed on 2026-11-16: 78.0000000000000001 has 16 digits after the point and is now
    refused under rule 9 (at most 12). With 12 digits a single number can no longer round
    onto the edge: 78.000000000001 is a double above 78, and refused under rule 11.

    Changed again on 2026-11-16: the 200 relative steps are refused under rule 8 now. That
    is the decision this test led up to: Chrome adds such steps up in single precision, so
    many of them end somewhere else in the preview than on the metal. With absolute
    commands every coordinate is read on its own and no steps add up; 78 written as 78 is
    on the edge.
    """
    assert_rejected(one_path("M76 20 h" + " 0.01" * 200 + " L76 30 Z"), 8, ProfileLimits())
    assert parse_profile_svg(one_path("M76 20 H78 L76 30 Z")).paths
    assert_rejected(one_path("M70 20 L78.0000000000000001 20 L70 30 Z"), 9, ProfileLimits())
    # Changed on 2026-11-16 (third time): 78.000000000001 was refused here under rule 11,
    # for lying outside. It has 12 digits after the point, finer than rule 9's 0.001 mm
    # grid, so it is refused under rule 9 now. On the grid the nearest number past the edge
    # is 78.001, refused under rule 11, and 78.000 is the edge itself.
    assert_rejected(one_path("M70 20 L78.000000000001 20 L70 30 Z"), 9, ProfileLimits())
    assert_rejected(one_path("M70 20 L78.001 20 L70 30 Z"), 11, ProfileLimits())
    assert parse_profile_svg(one_path("M70 20 L78.000 20 L70 30 Z")).paths


@pytest.mark.parametrize(
    "point",
    [
        "1.999 20",
        "78.001 20",
        "20 8.999",
        "20 52.001",
        # Changed on 2026-11-16 from 1.9999999999999998, 78.00000000000001,
        # 8.999999999999998 and 52.00000000000001, the nearest doubles to the edges: rule 9
        # now refuses more than 12 digits after the point first. Changed again on 2026-11-16
        # from 1.999999999999, 78.000000000001, 8.999999999999 and 52.000000000001: rule 9
        # allows 3 digits after the point now and refuses those first (the test after this
        # one). On the grid, 1.999, 78.001, 8.999 and 52.001 above are the nearest numbers
        # past the edges.
        "0 0",
        "-40 30",
        "40 -30",
        "80 61",
        # Changed by the fixer from 1e300 and -1e300, and again on 2026-11-16 from 1e38,
        # -1e38 and a 38-digit number, and a third time that day from
        # 9999999.999999999999e12, -9999999.999999999999e12 and 9999999: rule 9 refuses
        # those first now (the test after this one). These are the largest it still reads.
        "999.999 20",
        "20 -999.999",
        "-999.999 999.999",
    ],
)
def test_point_outside_the_window_is_rejected_however_slightly(point):
    assert_rejected(one_path(f"M{point} L40 30 L50 40 Z"), 11)
    assert_rejected(one_path(f"M40 30 L{point} L50 40 Z"), 11)
    assert_rejected(one_path(f"M40 30 L50 40 L{point}"), 11)
    assert_rejected(one_path(f"M40 30 L50 40 L60 30 Z M{point}"), 11)
    # Changed on 2026-11-16: the T form is refused under rule 8 now, before its point is
    # worked out. Its curve, the control point (45,20) mirrored through (50,30), is written
    # out as Q and still reaches the point.
    assert_rejected(one_path(f"M40 30 Q45 20 50 30 T{point} Z"), 8)
    assert_rejected(one_path(f"M40 30 Q45 20 50 30 Q55 40 {point} Z"), 11)
    assert_rejected(one_path(f"M40 30 C45 20 50 40 {point} Z"), 11)


@pytest.mark.parametrize(
    "point",
    [
        "1.999999999999 20",
        "78.000000000001 20",
        "20 8.999999999999",
        "20 52.000000000001",
        "9999999.999999999999e12 20",
        "20 -9999999.999999999999e12",
        "9999999 20",
    ],
)
def test_points_past_the_window_that_rule_9_reads_no_more_are_refused_first(point):
    # Added on 2026-11-16 (third time): these were refused under rule 11 in the test above,
    # for lying outside. Their numbers are off the 0.001 mm grid, or have more than 3 digits
    # before the point, so rule 9 refuses them before any point is placed.
    assert_rejected(one_path(f"M{point} L40 30 L50 40 Z"), 9)
    assert_rejected(one_path(f"M40 30 L50 40 L60 30 Z M{point}"), 9)
    assert_rejected(one_path(f"M40 30 C45 20 50 40 {point} Z"), 9)


@pytest.mark.parametrize(
    "d",
    [
        "M70 20 L80 20 L80 30 z",
        "M70 20 H79 V30 Z",
        "M70 20 H1 V30 Z",
        "M70 20 V8 H60 Z",
        "M70 20 V60 H60 Z",
        "M10 50 L20 50 L20 40 Z M10 55 L15 55 L15 50 z",
    ],
)
def test_axis_commands_are_checked_at_the_point_they_reach(d):
    # Changed on 2026-11-16: four of these were relative (l, h, v and m after Z) and were
    # refused here under rule 11. Their letters are refused under rule 8 now, before any
    # point is worked out, so they are written here as the absolute points they reached.
    assert_rejected(one_path(d), 11)


@pytest.mark.parametrize(
    "d",
    [
        "M70 20 l10 0 l0 10 z",
        "M70 20 h-69 V30 Z",
        "M70 20 v40 H60 Z",
        "M10 50 L20 50 L20 40 Z m0 5 l5 0 l0 -5 z",
    ],
)
def test_relative_steps_that_would_leave_the_window_are_refused_for_being_relative(d):
    assert_rejected(one_path(d), 8)


def test_curve_that_bulges_out_of_the_window_between_inside_end_points_is_rejected():
    # Ends at y = 10, control point at y = 0: the middle of the curve is at y = 5.
    assert_rejected(one_path("M10 10 Q40 0 70 10 L40 20 Z"), 11)
    # Ends at x = 70, control points at x = 86: the middle of the curve is at x = 82.
    assert_rejected(one_path("M70 20 C86 20 86 40 70 40 L60 30 Z"), 11)


def test_curve_that_stays_inside_is_accepted_even_with_a_control_point_outside():
    # Control point at y = 8 is above the window, but the curve only reaches y = 10.
    (ring,) = rings_of("M10 12 Q40 8 70 12 L40 20 Z", ProfileLimits())

    assert min(y for _, y in ring) == pytest.approx(10.0, abs=0.01)


@pytest.mark.parametrize(
    "d",
    [
        "M2 12 Q2 9 5 9 L78 9 L78 52 L2 52 Z",
        "M10 9 C40 9 0 9 30 9 L30 20 Z",
        "M2 20 C2 40 2 10 2 30 L20 30 Z",
        # Changed on 2026-11-16 from "... T40 52 ...", refused now (SMOOTH_PATHS above).
        "M78 52 Q70 52 60 52 Q50 52 40 52 L50 40 Z",
        "M75 52 C78 52 78 52 78 49 L78 9 L2 9 L2 52 Z",
    ],
)
def test_curve_drawn_along_the_edge_of_the_window_is_accepted(d):
    (ring,) = rings_of(d, ProfileLimits())

    assert all(2.0 <= x <= 78.0 and 9.0 <= y <= 52.0 for x, y in ring)
    assert len(ring) > 10


def test_stray_move_outside_the_window_is_rejected_though_it_draws_nothing():
    assert_rejected(one_path(f"M0 0 {SQUARE}"), 11)
    assert_rejected(one_path(f"{SQUARE} M100 100"), 11)
    assert_rejected(one_path(f"{SQUARE} M100 100 L101 101"), 11)
    assert_rejected(document(SQUARE_PATH + '<path d="M79 30"/>'), 11)


def test_window_comes_from_the_limits():
    whole_face = ProfileLimits(engrave_window_mm=(0.0, 0.0, 80.0, 61.0))
    corner_to_corner = one_path("M0 0 L80 0 L80 61 L0 61 Z")

    assert parse_profile_svg(corner_to_corner, whole_face).paths
    assert_rejected(corner_to_corner, 11)
    assert_rejected(VALID, 11, ProfileLimits(engrave_window_mm=(30.0, 9.0, 78.0, 52.0)))


def test_curve_too_large_to_flatten_is_rejected_as_outside_the_window():
    # Changed on 2026-11-16 (third time): these three were refused here under rule 11. Rule
    # 9 refuses their numbers first now (exponents, more than 3 digits before the point).
    assert_rejected(one_path("M10 10 C1e9 1e9 -1e9 -1e9 20 20 Z"), 9)
    assert_rejected(one_path("M10 10 Q1e12 -1e12 20 20 Z"), 9)
    big = "9999999.999999999999e12"
    assert_rejected(one_path(f"M10 10 C{big} {big} -{big} -{big} 20 20 Z"), 9, FAR)
    # With every number under 1000, the largest curve rule 9 can write is cut into at most
    # sqrt(6 * 4000 * sqrt(2) / 0.08) = 652 steps, far below the flattener's limit, and is
    # refused for leaving the window. The limit is still reached with a finer tolerance.
    big = "999.999"
    assert_rejected(one_path(f"M10 10 C{big} {big} -{big} -{big} 20 20 Z"), 11)
    tiny_tolerance = ProfileLimits(
        engrave_window_mm=FAR.engrave_window_mm, flatten_tolerance_mm=1e-9
    )
    with pytest.raises(ArtworkError, match=r"far too large .*engraving profile rule 11\)"):
        parse_profile_svg(one_path(f"M10 10 C{big} {big} -{big} -{big} 20 20 Z"), tiny_tolerance)


def test_flattening_tolerance_comes_from_the_limits():
    curve = one_path("M20 20 Q40 10 60 20 L40 40 Z")

    fine = parse_profile_svg(curve, ProfileLimits(flatten_tolerance_mm=0.001)).paths[0].rings[0]
    standard = parse_profile_svg(curve).paths[0].rings[0]
    coarse = parse_profile_svg(curve, ProfileLimits(flatten_tolerance_mm=1.0)).paths[0].rings[0]

    assert len(fine) > len(standard) > len(coarse)
    # Second difference (0, 20): sqrt(20 / (4 * 1.0)) = 2.24, so three chords at 1 mm,
    # and sqrt(20 / (4 * 0.01)) = 22.4, so twenty-three at the standard 0.01 mm.
    assert len(coarse) == 1 + 3 + 1
    assert len(standard) == 1 + 23 + 1


@pytest.mark.parametrize("tolerance", [0.0, -0.01, math.nan, math.inf])
def test_limits_with_an_unusable_tolerance_are_a_programming_error(tolerance):
    with pytest.raises(ValueError, match="tolerance"):
        parse_profile_svg(VALID, ProfileLimits(flatten_tolerance_mm=tolerance))


# --------------------------------------------- subpaths that enclose nothing


@pytest.mark.parametrize(
    "d",
    [
        "",
        "   ",
        "M20 20",
        "M20 20 Z",
        "M20 20 L30 30",
        "M20 20 L30 30 Z",
        "M20 20 L30 30 L40 40 Z",
        "M20 20 L40 40 L30 30 L50 50 L25 25 Z",
        "M20 20 H30 H40 H25 Z",
        "M20 20 L20 20 L20 20 Z",
        "M20 20 M30 30 M40 40",
        "M20 20 L30 20 Z M40 40 L40 45",
        "M20 20 C30 30 40 40 50 50 Z",
        "M20 20 Q20 20 20 20 Z",
        # Changed on 2026-11-16 from "M20 20 T30 30 T25 25", refused under rule 8 now
        # (SMOOTH_PATHS above). These are the curves the two T drew, written out.
        "M20 20 Q20 20 30 30 Q40 40 25 25",
    ],
)
def test_file_whose_every_subpath_encloses_nothing_has_nothing_to_engrave(d):
    with pytest.raises(ArtworkError, match="nothing to engrave"):
        parse_profile_svg(one_path(d))


def test_subpath_that_encloses_nothing_is_dropped_and_its_neighbours_kept():
    rings = rings_of("M5 5 L6 6 M10 10 L20 10 L20 20 Z M30 30 Z M40 40 L50 50 L60 60 Z")

    assert rings == (TRIANGLE,)


def test_path_that_draws_nothing_is_dropped_and_the_other_paths_kept():
    body = (
        '<path d="M20 20 L30 30" fill-rule="evenodd"/>'
        f'<path d="{SQUARE}" fill-rule="evenodd"/>'
        '<path d=""/>'
        '<path d="M30 30 L40 30 L40 40 Z"/>'
    )

    artwork = parse_profile_svg(document(body))

    assert artwork.paths == (
        FilledPath(rings=(SQUARE_RING,), fill_rule="evenodd"),
        FilledPath(rings=(((30.0, 30.0), (40.0, 30.0), (40.0, 40.0)),), fill_rule="nonzero"),
    )


def test_bowtie_is_kept_although_its_signed_area_is_zero():
    # The two triangles are wound opposite ways, so the usual area formula gives zero.
    # Both are filled all the same, so the ring must not be mistaken for an empty one.
    (ring,) = rings_of("M10 10 L20 20 L20 10 L10 20 Z")

    assert ring == ((10.0, 10.0), (20.0, 20.0), (20.0, 10.0), (10.0, 20.0))
    assert signed_area(ring) == 0.0


def test_ring_traced_there_and_back_is_kept_for_the_fill_rule_to_decide():
    # Round the triangle and back again fills nothing under either rule. Working that out
    # is the fill rule's job (Region does it exactly), so the parser keeps the ring: only
    # a ring whose points all lie on one line is dropped here.
    (ring,) = rings_of("M10 10 L20 10 L20 20 L10 10 L20 20 L20 10 Z")

    assert ring == (*TRIANGLE, (10.0, 10.0), (20.0, 20.0), (20.0, 10.0))


@pytest.mark.parametrize(
    "d",
    [
        "M10 10 C20 13 30 16 40 19 Z",
        "M10 10 Q17 12.1 40 19 Z",
        "M10 10 L20 13 L40 19 L30 16 Z",
        "M10.1 10.03 L20.3 13.09 L40.7 19.21 Z",
        # Changed on 2026-11-16 from "... S25 14.5 13 10.9 Z", refused under rule 8 now
        # (SMOOTH_PATHS above). (30,16) mirrored through (40,19) is (50,22), written out.
        "M10 10 C20 13 30 16 40 19 C50 22 25 14.5 13 10.9 Z",
    ],
)
def test_ring_along_a_sloping_line_is_dropped_though_rounding_bends_it_a_hair(d):
    # Every control point is on the line y = 0.3 x + 7. The flattened points come out a
    # few 1e-15 mm off it, which is not a shape.
    with pytest.raises(ArtworkError, match="nothing to engrave"):
        parse_profile_svg(one_path(d))

    assert rings_of(f"{d} M10 10 L20 10 L20 20 Z") == (TRIANGLE,)


def test_thin_sliver_is_kept():
    # A micrometre wide: far too thin to see, but it is a shape, and the parser does not
    # judge what is worth engraving.
    level = ((10.0, 10.0), (40.0, 10.0), (40.0, 10.001))
    sloping = ((10.0, 10.0), (40.0, 19.0), (25.0, 14.501))

    assert rings_of("M10 10 L40 10 L40 10.001 Z") == (level,)
    assert rings_of("M10 10 L40 19 L25 14.501 Z") == (sloping,)


def test_far_apart_points_are_never_mistaken_for_a_line():
    # With coordinates this large the arithmetic of the line test overflows. When in
    # doubt the ring is kept: dropping it would change the picture, keeping it cannot.
    #
    # Changed by the fixer. These files are now refused under rule 9 before the line
    # test sees them, because Chrome cannot read an exponent above 38; and the largest
    # numbers the profile still reads (about 1e39, times 200,000 relative steps) cannot
    # overflow it. The line test's own guarantee is still checked, directly, in case the
    # number limit is ever relaxed.
    anywhere = ProfileLimits(engrave_window_mm=(-math.inf, -math.inf, math.inf, math.inf))

    far = 7e307
    for d, ring in (
        ("M-1e308 0 L1e308 0 L0 1e308 Z", ((-1e308, 0.0), (1e308, 0.0), (0.0, 1e308))),
        ("M0 0 L1e200 0 L0 1e200 Z", ((0.0, 0.0), (1e200, 0.0), (0.0, 1e200))),
        ("M-7e307 -7e307 L7e307 7e307 L7e307 -7e307", ((-far, -far), (far, far), (far, -far))),
    ):
        assert_rejected(one_path(d), 9, anywhere)
        assert not profile._lies_on_one_line(ring)


# Added on 2026-11-16. The station's rule for empty artwork is the profile's rule, and the
# backend and the admin page apply it to the same flattened points: a subpath is dropped
# when it has fewer than 3 points once exact repeats are gone, or when all its points lie
# within 1e-9 mm of the line through its first point and the point farthest from it. Until
# then the backend measured 1e-6 mm over vertices and control points and the admin page a
# cross product above 1e-9, so one file could pass two checkers and fail the third.


# Changed on 2026-11-16 (third time): the files here had numbers finer than rule 9's 0.001 mm
# grid (20.0000005, 40.00001, 20.000000002, 20.0000000005, 20.00001), which are refused under
# rule 9 now (the first test below). Their twins on the grid follow. On the grid, a point of
# a polyline is either exactly on the line through two others or at least 1e-6 / 87.3 =
# 1.1e-8 mm off it (87.3 mm is the window's diagonal), so the 1e-9 mm of the test matters
# only for the points of flattened curves; the test itself is checked on rings directly.


@pytest.mark.parametrize(
    "d",
    [
        "M20 20 L60 20 L60 20.0000005 Z",
        "M40 30 L40.00001 30 L40 30.00001 Z",
        "M20 20 L60 20 L40 20.000000002 Z",
        "M20 20 L60 20 L40 20.0000000005 Z",
        "M20 20 L60 20 Q40 20.00001 20 20 Z",
        "M20 20 L21 20.0000000001 L60 20 L40 20.0000000002 Z",
    ],
)
def test_subpaths_finer_than_the_grid_are_refused_under_rule_9(d):
    assert_rejected(one_path(d), 9)


@pytest.mark.parametrize(
    ("d", "why"),
    [
        ("M20 20 L60 20 L60 20.001 Z", "a triangle 0.001 mm thin, one step of the grid"),
        ("M40 30 L40.001 30 L40 30.001 Z", "a triangle of 0.001 mm"),
        ("M20 20 L60 20 L40 20.001 Z", "a point 0.001 mm off the line"),
        ("M20 20 L60 20 Q40 20.1 20 20 Z", "a curve whose flattened points bend 0.04 mm"),
    ],
)
def test_subpath_more_than_a_nanometre_off_its_line_is_kept(d, why):
    (ring,) = rings_of(d, ProfileLimits())

    assert len(ring) >= 3, why


@pytest.mark.parametrize(
    ("d", "why"),
    [
        ("M20 20 L60 20 L40 20 Z", "a point on the line"),
        (
            "M20 20 L60 20 Q40 20.001 20 20 Z",
            "a control point 0.001 mm off the line, but a curve so flat that it is cut into "
            "one step, so its only flattened point is its end",
        ),
    ],
)
def test_subpath_within_a_nanometre_of_its_line_is_dropped(d, why):
    with pytest.raises(ArtworkError, match="nothing to engrave"):
        parse_profile_svg(one_path(d))

    assert rings_of(f"{d} {SQUARE}", ProfileLimits()) == (SQUARE_RING,), why


def test_the_line_runs_from_the_first_point_to_the_one_farthest_from_it():
    # (60,20) is the farthest point from (20,20); every other point lies within 1e-9 mm of
    # the line through those two. Measured from the line through (20,20) and the next
    # point, (21, 20.0000000001), (60,20) would be 3.9e-9 mm off it and the subpath kept.
    # Changed on 2026-11-16 (third time): this ring was a file, which rule 9 refuses now
    # (above); a polyline on the grid cannot come this close to a line without lying on it.
    ring = ((20.0, 20.0), (21.0, 20.0000000001), (60.0, 20.0), (40.0, 20.0000000002))
    assert profile._lies_on_one_line(ring) is True

    assert profile._lies_on_one_line(((0.0, 0.0), (1.0, 1e-6), (2.0, 0.0))) is False
    assert profile._lies_on_one_line(((0.0, 0.0), (1.0, 5e-10), (2.0, 0.0))) is True


# ------------------------------------------------------------- rich SVG is refused


def test_rich_svg_is_not_a_profile_file_until_it_is_converted():
    rich_shifted = (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="81mm" height="62mm" '
        b'viewBox="-0.5 -0.5 81 62"><rect x="10" y="10" width="20" height="10"/></svg>'
    )
    assert_rejected(rich_shifted, 4)

    rich_non_ascii = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="80mm" height="61mm" '
        'viewBox="0 0 80 61" data-engraving-profile="1"><title>caf\u00e9</title>'
        '<path d="M10 10 L20 10 L20 20 Z"/></svg>'
    ).encode()
    assert_rejected(rich_non_ascii, 1)


# ------------------------------------------------------------------------ writing

FRAME = FilledPath(
    rings=(SQUARE_RING, ((25.0, 25.0), (25.0, 35.0), (55.0, 35.0), (55.0, 25.0))),
    fill_rule="evenodd",
)
WEDGE = FilledPath(rings=(((30.5, 28.25), (50.0, 28.125), (40.0, 32.0)),))


def test_written_file_is_exactly_these_bytes():
    written = write_profile_svg([FRAME, WEDGE], title="NESSDAN")

    assert written == (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<svg xmlns="http://www.w3.org/2000/svg" width="80mm" height="61mm" '
        b'viewBox="0 0 80 61" data-engraving-profile="1">\n'
        b"  <title>NESSDAN</title>\n"
        b'  <path d="M20 20 L60 20 L60 40 L20 40 Z M25 25 L25 35 L55 35 L55 25 Z" '
        b'fill-rule="evenodd"/>\n'
        b'  <path d="M30.5 28.25 L50 28.125 L40 32 Z"/>\n'
        b"</svg>\n"
    )


def test_written_file_parses_back_to_the_same_paths():
    assert parse_profile_svg(write_profile_svg([FRAME, WEDGE], title="NESSDAN")).paths == (
        FRAME,
        WEDGE,
    )
    assert parse_profile_svg(write_profile_svg((WEDGE,))).paths == (WEDGE,)


def test_title_is_left_out_unless_given():
    assert b"<title" not in write_profile_svg([WEDGE])
    assert b"<title></title>" in write_profile_svg([WEDGE], title="")


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (20.0, "20"),
        (7.1, "7.1"),
        (7.1000004, "7.1"),
        (7.0996, "7.1"),
        (0.0005000001, "0.001"),
        (-0.0005000001, "-0.001"),
        (0.0004999999, "0"),
        (-12.3456, "-12.346"),
        (0.1 + 0.2, "0.3"),
        (12.3456, "12.346"),
        (12.3454, "12.345"),
        (0.0004, "0"),
        (-0.0004, "0"),
        (-0.0, "0"),
        (1e-7, "0"),
        (-3.25, "-3.25"),
        (100.0, "100"),
        (0.125, "0.125"),
        (0.001, "0.001"),
        (59.9996, "60"),
        # Changed on 2026-11-16 (third time): (1234567.891, "1234567.891") and (1e21,
        # "1000000000000000000000") were here. Rule 9 allows at most 3 digits before the
        # point now, so those are refused (the test after this one). Added: values that round
        # to a whole number, to -0 and from just below the grid, and the largest there are.
        (69.9999962, "70"),
        (70.0000038, "70"),
        (2.9999995, "3"),
        (-2.9999995, "-3"),
        (77.99951, "78"),
        (0.00049, "0"),
        (-0.00049, "0"),
        (-0.0004999999, "0"),
        (1e-300, "0"),
        (-1e-300, "0"),
        (5e-324, "0"),
        (-5e-324, "0"),
        (0.0009999, "0.001"),
        (-0.0009999, "-0.001"),
        (1.0004999, "1"),
        (-1.0005001, "-1.001"),
        (999.999, "999.999"),
        (999.9994, "999.999"),
        (-999.9994, "-999.999"),
    ],
)
def test_coordinates_are_written_with_at_most_three_decimals_and_no_padding(value, text):
    written = write_profile_svg([FilledPath(rings=(((value, 1.0), (2.0, 3.0), (4.0, 5.0)),))])

    assert f'<path d="M{text} 1 L2 3 L4 5 Z"/>'.encode() in written


@pytest.mark.parametrize(
    "value", [999.9995, 1000.0, -999.9995, -1000.0, 1234567.891, 1e21, -1e300, 2.0**1023]
)
def test_coordinate_beyond_what_rule_9_can_write_is_never_written(value):
    # Rule 9 allows at most 3 digits before the point, so 999.999 either way is the
    # largest coordinate a profile file can hold. The engrave window is far inside that.
    with pytest.raises(ValueError, match=r"-999\.999 to 999\.999"):
        write_profile_svg([FilledPath(rings=(((value, 1.0), (2.0, 3.0), (4.0, 5.0)),))])

    with pytest.raises(ValueError, match=r"-999\.999 to 999\.999"):
        write_profile_svg([FilledPath(rings=(((1.0, value), (2.0, 3.0), (4.0, 5.0)),))])


GRID_NUMBER = re.compile(r"-?[0-9]{1,3}(\.[0-9]{1,3})?")
"""A number exactly as rule 9 allows it in path data."""


def grid_values():
    """Values on the grid, a hair either side of it and halfway between two of its points,
    from -999.9994 to 999.9994."""
    on_grid = st.integers(-999_999, 999_999).map(lambda k: k / 1000)
    nudged = st.tuples(
        st.integers(-999_999, 999_999), st.sampled_from([-0.5004, -0.4996, -1e-9, 1e-9, 0.4996])
    ).map(lambda pair: (pair[0] + pair[1]) / 1000)
    anywhere = st.floats(min_value=-999.9994, max_value=999.9994)
    tiny = st.floats(min_value=-0.0004999, max_value=0.0004999)
    return st.one_of(on_grid, nudged, anywhere, tiny).filter(lambda v: abs(v) <= 999.9994)


@settings(max_examples=500, deadline=None)
@given(value=grid_values(), other=grid_values())
def test_every_written_coordinate_is_on_the_grid_and_parses_with_rule_9(value, other):
    # The point and the corners of a fixed triangle: the ring never lies on one line, and
    # where the point is written onto a corner next to it, that corner is the one dropped.
    ring = ((value, other), (0.25, 0.5), (0.75, 0.25), (0.25, 0.25))
    written = write_profile_svg([FilledPath(rings=(ring,))])
    (d,) = re.findall(r' d="([^"]*)"', written.decode())
    numbers = d.replace("M", "").replace("L", "").replace("Z", "").split()

    assert all(GRID_NUMBER.fullmatch(number) for number in numbers), d
    assert all(number != "-0" for number in numbers), d
    (parsed,) = parse_profile_svg(written, FAR).paths[0].rings
    assert abs(parsed[0][0] - value) <= 0.0005 + 1e-12
    assert abs(parsed[0][1] - other) <= 0.0005 + 1e-12
    assert parsed[0] == (float(numbers[0]), float(numbers[1]))


def test_title_text_is_escaped():
    written = write_profile_svg([WEDGE], title="A & B <c> \"q\" 'r' ]]> ~")

    assert b"<title>A &amp; B &lt;c&gt; \"q\" 'r' ]]&gt; ~</title>" in written
    assert parse_profile_svg(written).paths == (WEDGE,)


def test_title_characters_outside_ascii_are_written_as_references():
    # The profile is pure ASCII. A reference keeps the title readable in a browser.
    written = write_profile_svg([WEDGE], title="Zo\xeb \N{BLACK STAR} \U0001f3ae\x7f\x85\xa0")

    assert b"<title>Zo&#235; &#9733; &#127918;&#127;&#133;&#160;</title>" in written
    assert written.isascii()
    assert parse_profile_svg(written).paths == (WEDGE,)


TITLE_CHARACTERS = st.characters(
    codec="utf-8", exclude_categories=["Cc"], exclude_characters="\U0000fffe\U0000ffff"
)


@settings(deadline=None)
@given(title=st.text(TITLE_CHARACTERS, max_size=40))
def test_any_title_gives_an_ascii_file_that_parses_back(title):
    written = write_profile_svg([WEDGE], title=title)

    assert written.isascii()
    assert parse_profile_svg(written).paths == (WEDGE,)


@pytest.mark.parametrize(
    "title",
    [
        "bell\x07",
        "nul\x00",
        "escape\x1b[0m",
        "two\nlines",
        "tab\there",
        "return\r",
        "\U0000fffe",
        "\U0000ffff",
        chr(0xD800),
        chr(0xDFFF),
    ],
    ids=ascii,
)
def test_title_that_xml_cannot_hold_is_refused(title):
    with pytest.raises(ValueError, match="title"):
        write_profile_svg([WEDGE], title=title)


def test_face_size_is_written_into_the_root():
    written = write_profile_svg([WEDGE], face_width_mm=100.0, face_height_mm=50.5)

    assert b'width="100mm" height="50.5mm" viewBox="0 0 100 50.5"' in written
    limits = ProfileLimits(face_width_mm=100.0, face_height_mm=50.5)
    assert parse_profile_svg(written, limits).paths == (WEDGE,)
    assert_rejected(written, 4)


@pytest.mark.parametrize("size", [0.0, -80.0, math.nan, math.inf, 80.0001])
def test_face_size_that_cannot_be_written_exactly_is_refused(size):
    with pytest.raises(ValueError, match="face"):
        write_profile_svg([WEDGE], face_width_mm=size)

    with pytest.raises(ValueError, match="face"):
        write_profile_svg([WEDGE], face_height_mm=size)


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_coordinate_that_is_not_finite_is_never_written(bad):
    with pytest.raises(ValueError, match="finite"):
        write_profile_svg([FilledPath(rings=(((20.0, 20.0), (bad, 20.0), (30.0, 30.0)),))])

    with pytest.raises(ValueError, match="finite"):
        write_profile_svg([FilledPath(rings=(((20.0, 20.0), (30.0, bad), (30.0, 30.0)),))])


def test_unknown_fill_rule_is_never_written():
    with pytest.raises(ValueError, match="fill rule"):
        write_profile_svg([FilledPath(rings=(SQUARE_RING,), fill_rule="winding")])


def test_paths_and_rings_with_nothing_in_them_are_written_as_they_are():
    written = write_profile_svg(
        [FilledPath(rings=()), FilledPath(rings=((), ((20.0, 20.0), (30.0, 30.0)))), WEDGE]
    )

    assert b'  <path d=""/>\n  <path d="M20 20 L30 30 Z"/>\n' in written
    assert parse_profile_svg(written).paths == (WEDGE,)


def test_nothing_to_write_gives_a_file_the_parser_refuses():
    with pytest.raises(ArtworkError, match=r"engraving profile rule 5\)"):
        parse_profile_svg(write_profile_svg([]))


inside_x = st.floats(min_value=12.0, max_value=68.0, allow_nan=False, allow_infinity=False)
inside_y = st.floats(min_value=19.0, max_value=42.0, allow_nan=False, allow_infinity=False)


@st.composite
def round_shapes(draw):
    """A ring of 3 to 12 corners on a circle of radius 2 to 10 mm inside the window: never
    in one line, and no two corners closer together than half a millimetre."""
    cx, cy = draw(inside_x), draw(inside_y)
    radius = draw(st.floats(min_value=2.0, max_value=10.0))
    corners = draw(st.integers(min_value=3, max_value=12))
    turn = draw(st.floats(min_value=0.0, max_value=6.283))
    return tuple(
        (
            cx + radius * math.cos(turn + 2.0 * math.pi * i / corners),
            cy + radius * math.sin(turn + 2.0 * math.pi * i / corners),
        )
        for i in range(corners)
    )


written_paths = st.lists(
    st.builds(
        FilledPath,
        rings=st.lists(round_shapes(), min_size=1, max_size=3).map(tuple),
        fill_rule=st.sampled_from(["nonzero", "evenodd"]),
    ),
    min_size=1,
    max_size=4,
)

NUMBER_AS_WRITTEN = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]{0,2}[1-9])?")


@settings(max_examples=150, deadline=None)
@given(paths=written_paths)
def test_writing_then_parsing_gives_the_same_rings_to_within_a_micrometre(paths):
    written = write_profile_svg(paths)

    assert write_profile_svg(paths) == written
    parsed = parse_profile_svg(written).paths
    assert len(parsed) == len(paths)
    for original, read_back in zip(paths, parsed, strict=True):
        assert read_back.fill_rule == original.fill_rule
        assert len(read_back.rings) == len(original.rings)
        for ring, ring_back in zip(original.rings, read_back.rings, strict=True):
            assert len(ring_back) == len(ring)
            for (x, y), (x_back, y_back) in zip(ring, ring_back, strict=True):
                assert abs(x_back - x) <= 0.001
                assert abs(y_back - y) <= 0.001


@settings(max_examples=100, deadline=None)
@given(paths=written_paths)
def test_written_path_data_uses_only_absolute_move_line_and_close(paths):
    written = write_profile_svg(paths).decode()

    for d in re.findall(r' d="([^"]*)"', written):
        tokens = d.replace("M", " M ").replace("L", " L ").replace("Z", " Z ").split()
        letters = [token for token in tokens if token in ("M", "L", "Z")]
        numbers = [token for token in tokens if token not in ("M", "L", "Z")]
        assert set(letters) == {"M", "L", "Z"}
        assert all(NUMBER_AS_WRITTEN.fullmatch(number) for number in numbers), d
        assert "-0 " not in d + " "


# ----------------------------------------------------------------------- messages


def test_message_is_one_sentence_naming_what_is_wrong_and_the_rule():
    with pytest.raises(ArtworkError) as refused:
        parse_profile_svg(document(SQUARE_PATH + '<rect width="5" height="5"/>'))

    message = str(refused.value)
    assert "<rect>" in message
    assert message.endswith(" (engraving profile rule 5).")
    assert message.count(".") == 1


def test_message_about_the_window_says_where_the_artwork_left_it():
    with pytest.raises(ArtworkError, match=r"x 78\.5, y 30 .*engraving profile rule 11\)"):
        parse_profile_svg(one_path("M40 30 L78.5 30 L40 40 Z"))


@pytest.mark.parametrize(
    "data",
    [
        document(SQUARE_PATH + "<" + "r" * 5000 + "/>"),
        document(SQUARE_PATH, root=ROOT + " " + "a" * 5000 + '="1"'),
        one_path(SQUARE, " " + "b" * 5000 + '="1"'),
        one_path(SQUARE + " &#127;"),
        one_path(SQUARE + " &#8238;"),
        one_path(SQUARE + " &#60;script&#62;&#34;&#39;"),
        document(f'<x xmlns="&lt;script&gt;"/>{SQUARE_PATH}'),
    ],
    ids=[
        "element name",
        "root attribute",
        "path attribute",
        "delete character",
        "bidi override",
        "markup in path data",
        "markup in a namespace",
    ],
)
def test_message_stays_short_and_plain_whatever_the_file_holds(data):
    # The message travels to the backend and onto a screen. Text taken from the file is
    # cut short, and a character from path data is shown by its code, never as itself.
    with pytest.raises(ArtworkError) as refused:
        parse_profile_svg(data)

    message = str(refused.value)
    assert len(message) < 200
    assert message.isascii()
    assert message.isprintable()
    assert "<script" not in message


# ------------------------------------------------- whatever is accepted is sound


def assert_sound(artwork: Artwork, data: bytes, limits: ProfileLimits) -> None:
    """What every accepted file must give, whatever was in it."""
    min_x, min_y, max_x, max_y = limits.engrave_window_mm
    assert artwork.sha256 == hashlib.sha256(data).hexdigest()
    assert (artwork.face_width_mm, artwork.face_height_mm) == (80.0, 61.0)
    assert len(artwork.paths) >= 1
    for path in artwork.paths:
        assert path.fill_rule in ("nonzero", "evenodd")
        assert len(path.rings) >= 1
        for ring in path.rings:
            assert len(ring) >= 3
            assert ring[0] != ring[-1]
            for (x, y), following in zip(ring, ring[1:] + ring[:1], strict=True):
                assert type(x) is float
                assert type(y) is float
                assert min_x <= x <= max_x
                assert min_y <= y <= max_y
                assert (x, y) != following


PATH_PIECES = st.sampled_from(
    [
        *"MmLlHhVvCcSsQqTtZzAa",
        *" ,-+.eE#",
        *" ,ML",
        *("0", "1", "2", "3", "9", "20", "30.5", "40", "52", "78"),
        *("1e1", "-.5", "5e-1", "007", "0.25"),
        *("M20 20", "L60 20", "L60 40", "Z", "h5", "v5"),
    ]
)


@settings(max_examples=500, deadline=None)
@given(pieces=st.lists(PATH_PIECES, max_size=30))
def test_any_path_data_is_refused_or_gives_sound_rings(pieces):
    data = one_path("".join(pieces))

    try:
        artwork = parse_profile_svg(data)
    except ArtworkError:
        return
    assert_sound(artwork, data, ProfileLimits())


@settings(max_examples=500, deadline=None)
@given(
    edits=st.lists(
        st.tuples(st.integers(0, len(EXAMPLE)), st.integers(0, 3), st.binary(max_size=3)),
        min_size=1,
        max_size=3,
    )
)
def test_damaged_file_is_refused_or_still_sound(edits):
    damaged = bytearray(EXAMPLE)
    for position, removed, inserted in edits:
        damaged[position : position + removed] = inserted
    data = bytes(damaged)

    try:
        artwork = parse_profile_svg(data)
    except ArtworkError:
        return
    assert_sound(artwork, data, ProfileLimits())


@settings(deadline=None)
@given(data=st.binary(max_size=200))
def test_arbitrary_bytes_never_raise_anything_but_an_artwork_error(data):
    with pytest.raises(ArtworkError):
        parse_profile_svg(data)


@pytest.mark.parametrize("data", ["text", bytearray(VALID), memoryview(VALID), None, 5, [VALID]])
def test_anything_but_bytes_is_a_programming_error(data):
    with pytest.raises(TypeError, match="bytes"):
        parse_profile_svg(data)


# --------------------------------------- path data against an independent reader

ARGUMENT_COUNTS = {"M": 2, "L": 2, "H": 1, "V": 1, "C": 6, "S": 4, "Q": 4, "T": 2}
tenths = st.integers(-200, 200).map(lambda value: format(value / 10, "g"))
separators = st.sampled_from([" ", ",", " , ", "  ", ", "])


@st.composite
def commands(draw, letters: str) -> str:
    """One command letter with its numbers once or twice over, as path data."""
    letter = draw(st.sampled_from(letters))
    count = ARGUMENT_COUNTS[letter.upper()] * draw(st.integers(1, 2))
    numbers = [draw(tenths) for _ in range(count)]
    return letter + draw(st.sampled_from(["", " "])) + draw(separators).join(numbers)


@st.composite
def subpaths(draw, drawing_letters: str = "LHVCQ", move_letters: str = "M") -> str:
    # Changed on 2026-11-16 from "LHVCSQT", with a filter that set aside an S after a Q or T
    # and a T after a C or S (svgelements mirrors those where SVG and Chrome do not). S and T
    # are refused under rule 8 now, so they are drawn only by the test of refusals below.
    drawing = draw(st.lists(commands(drawing_letters), min_size=2, max_size=5))
    return " ".join([draw(commands(move_letters)), *drawing, draw(st.sampled_from(["Z", "z", ""]))])


def bulge(outline) -> float:
    """How far the points stray from the straight line through the first of them and the
    one farthest from it. Zero for points in one line."""
    offsets = np.asarray(outline, dtype=float) - np.asarray(outline[0], dtype=float)
    far_x, far_y = offsets[np.argmax((offsets**2).sum(axis=1))]
    length = math.hypot(far_x, far_y)
    if length == 0.0:
        return 0.0
    return float(np.abs(offsets[:, 0] * far_y - offsets[:, 1] * far_x).max() / length)


def farthest(points, ring) -> float:
    """The largest distance from any of ``points`` to the closed polyline ``ring``."""
    p = np.asarray(points, dtype=float)[:, None, :]
    a = np.asarray(ring, dtype=float)[None, :, :]
    b = np.roll(a, -1, axis=1)
    edge = b - a
    length_sq = (edge**2).sum(axis=2)
    along = ((p - a) * edge).sum(axis=2) / np.where(length_sq == 0.0, 1.0, length_sq)
    nearest = a + np.clip(along, 0.0, 1.0)[:, :, None] * edge
    return float(np.sqrt(((p - nearest) ** 2).sum(axis=2)).min(axis=1).max())


@settings(max_examples=100, deadline=None)
@given(parts=st.lists(subpaths(), min_size=1, max_size=3))
def test_path_data_is_read_the_way_svgelements_reads_it(parts):
    # svgelements is a full SVG reader written by other people. Our reader must put every
    # subpath where it does: that covers repeated arguments, H and V. Changed on 2026-11-16:
    # the commands drawn here were absolute and relative alike; relative commands are refused
    # now (the test below), so only absolute ones are drawn, and where Z leaves the pen no
    # longer matters. Changed again that day: S and T, whose mirrored control points this
    # also covered, are refused now as well.
    svgelements = pytest.importorskip("svgelements")
    d = " ".join(parts)
    pieces: list[list[np.ndarray]] = []
    for segment in svgelements.Path(d):
        if isinstance(segment, svgelements.Move):
            pieces.append([])
        elif not isinstance(segment, svgelements.Close):
            pieces[-1].append(segment.npoint(np.linspace(0.0, 1.0, 201)))
    outlines = [np.concatenate(curves) for curves in pieces]
    # Ours drops a subpath whose points all lie on one line, and then the two lists would
    # not line up. Such examples are set aside; every other subpath must be there.
    assume(all(bulge(outline) > 0.1 for outline in outlines))

    rings = rings_of(d, ProfileLimits(engrave_window_mm=(-1e6, -1e6, 1e6, 1e6)))

    assert len(rings) == len(outlines)
    for ring, outline in zip(rings, outlines, strict=True):
        # Every point of the true curve is within the flattening tolerance of our ring,
        # and every corner of our ring is that close to the true curve. The second check
        # allows for the 200 chords the true curve is sampled with here.
        assert farthest(outline, ring) <= 0.01 + 1e-9
        assert farthest(ring, outline) <= 0.01 + 0.0025


@settings(max_examples=100, deadline=None)
@given(
    absolute=st.lists(subpaths(), max_size=2),
    relative=subpaths(drawing_letters="LlHhVvCcSsQqTt", move_letters="Mm"),
    place=st.integers(0, 2),
)
def test_path_data_with_any_relative_or_smooth_command_is_refused_under_rule_8(
    absolute, relative, place
):
    # The same kind of path data as above, where a relative command may be the move or any
    # drawing command. Whenever one is, the file is refused under rule 8, wherever it stands.
    # Changed on 2026-11-16: the absolute S and T drawn here among the rest are refused under
    # rule 8 too now (SMOOTH_PATHS above), so they count with the relative letters.
    parts = list(absolute)
    parts.insert(min(place, len(parts)), relative)
    d = " ".join(parts)
    letters = {character for character in d if character.isalpha() and character not in "eE"}
    data = one_path(d)
    wide = ProfileLimits(engrave_window_mm=(-1e6, -1e6, 1e6, 1e6))

    if letters & set(RELATIVE_LETTERS + "ST"):
        assert_rejected(data, 8, wide)
        return
    try:
        parse_profile_svg(data, wide)
        refusal = ""
    except ArtworkError as error:
        refusal = str(error)
    # Every subpath may happen to lie on one line; that is the only other refusal.
    assert refusal in ("", "The artwork has no filled shape, so there is nothing to engrave.")


# -------------------------------------------------------------------------- package


def test_package_exports_the_profile_functions():
    assert geometry.ProfileLimits is ProfileLimits
    assert geometry.parse_profile_svg is parse_profile_svg
    assert geometry.write_profile_svg is write_profile_svg
    assert geometry.check_profile_svg is check_profile_svg


def test_profile_limits_default_to_the_documented_values():
    limits = ProfileLimits()

    assert (limits.max_bytes, limits.max_paths, limits.max_commands) == (1_000_000, 2_000, 200_000)
    assert (limits.face_width_mm, limits.face_height_mm) == (80.0, 61.0)
    assert limits.engrave_window_mm == (2.0, 9.0, 78.0, 52.0)
    assert limits.flatten_tolerance_mm == 0.01
    with pytest.raises(AttributeError):
        limits.max_bytes = 5


def test_profile_limits_take_the_contract_s_fields_in_the_contract_s_order():
    limits = ProfileLimits(500, 20, 3000, 100.0, 50.0, (1.0, 2.0, 99.0, 48.0), 0.02)

    assert (limits.max_bytes, limits.max_paths, limits.max_commands) == (500, 20, 3000)
    assert (limits.face_width_mm, limits.face_height_mm) == (100.0, 50.0)
    assert limits.engrave_window_mm == (1.0, 2.0, 99.0, 48.0)
    assert limits.flatten_tolerance_mm == 0.02


def test_point_limit_is_an_addition_to_the_contract_with_a_roomy_default():
    # Five flattened points for every command the profile allows.
    assert ProfileLimits().max_points == 1_000_000
