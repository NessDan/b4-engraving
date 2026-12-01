"""The engraving profile: the one artwork format the station accepts.

The specification is ``docs/engraving-profile.md``. Whatever this module accepts is burned
into metal, so it refuses anything the document does not plainly allow and never repairs,
clips or guesses. Each refusal names the numbered rule of the document that was broken.

A file is checked in this order, and the first problem found is the one reported:

1. The bytes, before any XML reader sees them: size, plain ASCII, the XML declaration,
   and no ``<!DOCTYPE`` or ``<!ENTITY`` anywhere (rules 1 and 2).
2. The XML: well-formed, and no processing instructions (rules 1 and 2).
3. The root element and its attributes (rules 3 and 4).
4. The elements under the root and their attributes, and how many paths (rules 5 to 7).
5. Every path's ``d`` text, read by the small reader in this module: commands, numbers,
   subpaths, and how many commands (rules 7 to 10).
6. Every point, after curves are flattened: how many there are (rule 7) and that each
   lies inside the engrave window (rule 11).

Where the document says nothing, the stricter reading is taken, so that this reader, the
backend's and a browser cannot take the same bytes for different pictures:

- The XML declaration, if there is one, must say version 1.0 and may name only UTF-8 as
  the encoding (rule 1 says so since 2026-11-16). The XML reader underneath would
  otherwise also read version 1.1 files and other encodings.
- No CDATA sections, and no text except inside ``<title>`` and ``<desc>``.
- The SVG namespace is declared once, as the plain ``xmlns`` of the root. No prefixes
  and no other namespace declarations anywhere.

Path data (rule 8) uses M L H V C Q Z, all absolute, and z, which means the same as Z.
Relative commands are refused: a browser turns them into coordinates by adding up steps in
single precision, this module in double, and 150,000 tiny relative steps ended 0.57 mm apart
in Chrome 157 (checked 2026-11-16). Smooth curves (S and T) are refused too: each takes its
first control point from the curve before it, so in a chain every step builds on the
rounding of the last, and 60,000 absolute T commands ended 0.228 mm apart in Chrome. Either
way the preview the owner approves could differ from what is burned. With these commands no
segment depends on arithmetic done on an earlier one: every coordinate is a number of the
file, read on its own. A refused letter is refused where it stands, before its numbers are
read.

Nothing to engrave: a subpath is dropped when it has fewer than 3 points once exact repeats
are removed, or when all its points, after curves are flattened, lie within 1e-9 mm of the
line through its first point and the point farthest from it. A file where every subpath is
dropped is refused. The backend and the admin page apply the same test to the same points,
so it is written here with plain arithmetic (no ``math.hypot``) that JavaScript repeats bit
for bit.

Numbers in path data (rule 9) lie on a 0.001 mm grid: an optional minus sign, 1 to 3
digits, and optionally a decimal point and 1 to 3 digits. No plus sign, no exponent, and
white space or a comma between two numbers. A browser keeps coordinates in single
precision, about seven significant digits: near x = 70 one step is 0.0000076 mm, so two
numbers closer than that are one number to Chrome, and a thin triangle between them has no
area in the preview while this module, in double precision, would burn it. On the grid two
different coordinates are at least 0.001 mm apart, more than a hundred such steps
anywhere on the face. Chrome 157 read every value from -999.999 to 999.999 in order, none
two alike, each within two single-precision steps of its value, and every spelling and
separator this module accepts the same way as the plain form (checked 2026-11-16). Until
then rule 9 allowed 7 digits before the point and 12 after it, signs, exponents, and
numbers run together as SVG allows.

The root's numbers (rule 4) are plain decimals with at most 7 digits before the point and
12 after it. They must equal the face's size exactly, so they cannot blur. SVG's grammar
allows more, but Chrome ignores a ``viewBox`` with a 43-digit number, or one ending in its
point.

This module reads path data itself and does not use svgelements.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from xml.etree import ElementTree

from laserstation.errors import ArtworkError
from laserstation.geometry.flatten import flatten_cubic, flatten_quadratic
from laserstation.model import Artwork, Bounds, FilledPath, Point

SVG_NAMESPACE = "http://www.w3.org/2000/svg"

# Element names as the XML reader gives them: "{namespace}name".
_SVG = "{" + SVG_NAMESPACE + "}"
_PATH = _SVG + "path"
_TEXT_TAGS = (_SVG + "title", _SVG + "desc")
_CHILD_TAGS = (_PATH, *_TEXT_TAGS)


@dataclass(frozen=True)
class ProfileLimits:
    """What a profile file may hold, and the face and window it is checked against."""

    max_bytes: int = 1_000_000
    max_paths: int = 2_000
    max_commands: int = 200_000
    face_width_mm: float = 80.0
    face_height_mm: float = 61.0
    engrave_window_mm: Bounds = (2.0, 9.0, 78.0, 52.0)
    """FACE min_x, min_y, max_x, max_y. Points on the edge are inside."""
    flatten_tolerance_mm: float = 0.01
    max_points: int = 1_000_000
    """The most points all paths together may have after curves are flattened (rule 7):
    one for each move, line, H and V, and one for each step a curve is cut into."""


DEFAULT_LIMITS = ProfileLimits()


def parse_profile_svg(data: bytes, limits: ProfileLimits = DEFAULT_LIMITS) -> Artwork:
    """Check a profile file against every rule and return its artwork, curves flattened.

    Raises ArtworkError naming the first rule broken, or saying that there is nothing to
    engrave when no path encloses any area. Raises TypeError if ``data`` is not bytes and
    ValueError if the limits' flattening tolerance is not a positive, finite number.

    A subpath whose points all lie on one line is left out of the result, and so is a path
    left with no subpaths. Nothing else about the input is changed. The result's
    ``sha256`` is of ``data`` exactly as given.
    """
    if not isinstance(data, bytes):
        raise TypeError("the artwork must be given as bytes")
    if not (math.isfinite(limits.flatten_tolerance_mm) and limits.flatten_tolerance_mm > 0.0):
        raise ValueError("the limits' flattening tolerance must be a positive, finite number")

    _check_bytes(data, limits)
    xml = _read_xml(data)
    _check_root(xml.elements[0], limits)
    path_elements = _check_children(xml.elements[1:], xml.stray_text, limits)

    # All the path data is read before any of it is flattened, so that a mistake in how a
    # path is written is reported before a point that lies outside the window.
    steps_of_paths = []
    commands = 0
    for element in path_elements:
        steps = _read_path_data(element.attributes["d"])
        commands += len(steps)
        if commands > limits.max_commands:
            raise _broken(7, f"The file has more than {limits.max_commands:,} path commands")
        steps_of_paths.append(steps)

    paths = []
    points_left = limits.max_points
    for element, steps in zip(path_elements, steps_of_paths, strict=True):
        subpaths = _trace(steps, limits, points_left)
        points_left -= sum(len(subpath) for subpath in subpaths)
        rings = [_without_repeats(subpath) for subpath in subpaths]
        rings = [ring for ring in rings if not _lies_on_one_line(ring)]
        if rings:
            fill_rule = element.attributes.get("fill-rule", "nonzero")
            paths.append(FilledPath(rings=tuple(rings), fill_rule=fill_rule))
    if not paths:
        raise ArtworkError("The artwork has no filled shape, so there is nothing to engrave.")

    return Artwork(
        face_width_mm=float(limits.face_width_mm),
        face_height_mm=float(limits.face_height_mm),
        paths=tuple(paths),
        sha256=hashlib.sha256(data).hexdigest(),
    )


def check_profile_svg(data: bytes, limits: ProfileLimits = DEFAULT_LIMITS) -> None:
    """Raise exactly what ``parse_profile_svg`` would raise, and return nothing."""
    parse_profile_svg(data, limits)


def write_profile_svg(
    paths: Sequence[FilledPath],
    *,
    face_width_mm: float = 80.0,
    face_height_mm: float = 61.0,
    title: str | None = None,
) -> bytes:
    """Write paths as a profile file: one ``<path>`` each, absolute M, L and Z only.

    Coordinates are rounded to the 0.001 mm grid of rule 9 and written without trailing
    zeros, exponents or plus signs, as 0 where they round to -0, and with a space between
    every two numbers. The same input always gives the same bytes, and they are pure
    ASCII: a title character outside ASCII is written as a character reference.

    Nothing is checked against an engrave window, and rings are written as they are, even
    ones that ``parse_profile_svg`` will leave out or refuse. An empty ring is skipped.

    Raises ValueError for a coordinate that is not finite or that rounds to more than
    999.999 either way (rule 9 has no way to write it), an unknown fill rule, a face size
    that is not positive or cannot be written exactly in three decimals, and a title with a
    control character or another character that XML cannot hold.
    """
    width = _face_size_text(face_width_mm)
    height = _face_size_text(face_height_mm)
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="{SVG_NAMESPACE}" width="{width}mm" height="{height}mm" '
        f'viewBox="0 0 {width} {height}" data-engraving-profile="1">',
    ]
    if title is not None:
        lines.append(f"  <title>{_title_text(title)}</title>")
    for path in paths:
        if path.fill_rule not in _FILL_RULES:
            raise ValueError(f"unknown fill rule {path.fill_rule!r}")
        d = " ".join(_ring_text(ring) for ring in path.rings if len(ring) > 0)
        fill_rule = ' fill-rule="evenodd"' if path.fill_rule == "evenodd" else ""
        lines.append(f'  <path d="{d}"{fill_rule}/>')
    lines.append("</svg>")
    return ("\n".join(lines) + "\n").encode("ascii")


# ----------------------------------------------------------------------- refusals


def _broken(rule: int, problem: str) -> ArtworkError:
    """The error for a file that breaks one numbered rule of the profile document.

    ``problem`` is one plain sentence without its full stop.
    """
    return ArtworkError(f"{problem} (engraving profile rule {rule}).")


_XML_NAMESPACE = "{http://www.w3.org/XML/1998/namespace}"


def _name(qualified: str) -> str:
    """An element or attribute name from the file, made safe to put in a message.

    The XML reader gives names as ``{namespace}name``. A name in XML's own namespace is
    shown with the ``xml:`` prefix the file must have used, as in ``xml:space``. In any
    other namespace only the name is shown: the root may declare no namespace but the
    plain SVG one, so no other prefix can be meant. Only the first 40 characters are
    shown: the rest of the message must stay readable whatever the file holds.
    """
    if qualified.startswith(_XML_NAMESPACE):
        name = "xml:" + qualified[len(_XML_NAMESPACE) :]
    else:
        name = qualified.rpartition("}")[2]
    return name if len(name) <= 40 else name[:40] + "..."


def _shown(character: str) -> str:
    """One character from path data, made safe to put in a message."""
    if character.isascii() and character.isalnum():
        return f"'{character}'"
    return f"the character U+{ord(character):04X}"


# ---------------------------------------------------- rules 1 and 2: bytes and XML

_PLAIN_BYTES = bytes([0x09, 0x0A, 0x0D, *range(0x20, 0x80)])
"""Tab, line feed, carriage return, and the rest of ASCII from the space up. Other bytes
below 0x20 are not allowed in XML at all, and a zero byte would let the XML reader take
the file for UTF-16."""

_XML_DECLARATION_START = re.compile(rb"<\?xml[ \t\r\n?]")

_XML_DECLARATION = re.compile(
    rb"<\?xml"
    rb"[ \t\r\n]+version[ \t\r\n]*=[ \t\r\n]*(?:\"1\.0\"|'1\.0')"
    rb"(?:[ \t\r\n]+encoding[ \t\r\n]*=[ \t\r\n]*(?:\"[Uu][Tt][Ff]-8\"|'[Uu][Tt][Ff]-8'))?"
    rb"(?:[ \t\r\n]+standalone[ \t\r\n]*=[ \t\r\n]*(?:\"(?:yes|no)\"|'(?:yes|no)'))?"
    rb"[ \t\r\n]*\?>"
)
"""The only XML declarations accepted: version 1.0, then optionally the encoding UTF-8,
then optionally standalone."""

_FORBIDDEN_MARKERS = (b"<!DOCTYPE", b"<!ENTITY")


def _check_bytes(data: bytes, limits: ProfileLimits) -> None:
    """Everything that is checked before an XML reader is allowed to see the file.

    The three byte sequences are refused wherever they stand, even inside a comment, so
    that nothing depends on two readers agreeing where a comment ends.
    """
    if len(data) > limits.max_bytes:
        raise _broken(1, f"The artwork file is larger than {limits.max_bytes:,} bytes")
    # translate() with a delete list returns the bytes that are left: here, the bad ones.
    if data.translate(None, _PLAIN_BYTES):
        raise _broken(1, "The artwork file holds a byte that is not plain ASCII text")
    if _XML_DECLARATION_START.match(data) and not _XML_DECLARATION.match(data):
        raise _broken(1, "The artwork file's XML declaration is not version 1.0 in UTF-8")
    if b"<![CDATA[" in data:
        raise _broken(1, "The artwork file contains a CDATA section, which the profile leaves out")
    for marker in _FORBIDDEN_MARKERS:
        if marker in data:
            found = marker.decode("ascii")
            raise _broken(2, f"The artwork file contains {found}, which is not allowed anywhere")


@dataclass(frozen=True)
class _Element:
    """One element of the file, as much of it as the rules look at."""

    tag: str
    """``{namespace}name``, or just the name for an element in no namespace."""
    attributes: dict[str, str]
    """Names are written like ``tag``. Namespace declarations are not among them."""
    namespaces: tuple[tuple[str, str], ...]
    """The (prefix, namespace) pairs this element declares. The prefix is "" for xmlns."""
    depth: int
    """0 for the root, 1 for the elements directly under it."""


class _Collector:
    """Receives the XML reader's events and keeps what the rules need.

    The reader calls these methods by name. Comments are ignored: there is no method for
    them, so the reader does not report them.
    """

    def __init__(self) -> None:
        self.elements: list[_Element] = []
        """Every element in document order, the root first."""
        self.instructions = 0
        """How many processing instructions the file has."""
        self.stray_text = False
        """True if anything but white space stands outside a <title> or <desc>."""
        self._open: list[str] = []
        self._declared: list[tuple[str, str]] = []

    def start_ns(self, prefix: str | None, namespace: str | None) -> None:
        # Reported just before the start of the element that carries the declaration.
        self._declared.append((prefix or "", namespace or ""))

    def start(self, tag: str, attributes: dict[str, str]) -> None:
        namespaces = tuple(self._declared)
        self._declared = []
        self.elements.append(_Element(tag, dict(attributes), namespaces, len(self._open)))
        self._open.append(tag)

    def end(self, _tag: str) -> None:
        self._open.pop()

    def data(self, text: str) -> None:
        # The text between tags, in pieces, with references already resolved.
        in_title_or_desc = bool(self._open) and self._open[-1] in _TEXT_TAGS
        if not in_title_or_desc and text.strip(" \t\n\r") != "":
            self.stray_text = True

    def pi(self, _target: str, _text: str | None = None) -> None:
        # The XML declaration is not reported here; everything else that starts with <?
        # is, whether before, inside or after the root element.
        self.instructions += 1

    def close(self) -> None:
        return None


def _read_xml(data: bytes) -> _Collector:
    """Read the file as XML and return what was collected from it.

    ``_check_bytes`` must have passed first. With no DOCTYPE the file cannot declare an
    entity, so the reader has nothing to expand beyond XML's five built-in references and
    numbered character references.
    """
    collector = _Collector()
    reader = ElementTree.XMLParser(target=collector)
    try:
        reader.feed(data)
        reader.close()
    except ElementTree.ParseError as not_xml:
        raise _broken(1, "The artwork file is not well-formed XML") from not_xml
    if collector.instructions:
        raise _broken(2, "The artwork file contains a processing instruction")
    return collector


# ------------------------------------------------ rules 3 and 4: the root element

_ROOT_ATTRIBUTES = ("width", "height", "viewBox", "data-engraving-profile")

_DECIMAL = r"[0-9]{1,7}(?:\.[0-9]{1,12})?"
"""1 to 7 digits, then optionally a decimal point and 1 to 12 more: rule 4's digit limits.
Nothing else: no sign, no exponent, no spaces. [0-9] matches only the ten ASCII digits.
Only ever used with fullmatch, so a longer number is refused, never cut in two."""
_MILLIMETRES = re.compile(rf"({_DECIMAL})mm")
_VIEW_BOX = re.compile(rf"({_DECIMAL}) ({_DECIMAL}) ({_DECIMAL}) ({_DECIMAL})")


def _check_root(root: _Element, limits: ProfileLimits) -> None:
    if root.tag != _SVG + "svg":
        raise _broken(3, "The artwork file's outermost element is not <svg> in the SVG namespace")
    if root.namespaces != (("", SVG_NAMESPACE),):
        raise _broken(4, "The <svg> element declares a namespace besides the plain SVG one")
    for name in root.attributes:
        if name not in _ROOT_ATTRIBUTES:
            raise _broken(4, f"The <svg> element has the attribute {_name(name)}, which it may not")
    for name in _ROOT_ATTRIBUTES:
        if name not in root.attributes:
            raise _broken(4, f"The <svg> element has no {name} attribute")

    face = (limits.face_width_mm, limits.face_height_mm)
    width = _MILLIMETRES.fullmatch(root.attributes["width"])
    height = _MILLIMETRES.fullmatch(root.attributes["height"])
    view_box = _VIEW_BOX.fullmatch(root.attributes["viewBox"])
    fits = False
    if width is not None and height is not None and view_box is not None:
        size = (float(width.group(1)), float(height.group(1)))
        box = tuple(float(number) for number in view_box.groups())
        fits = size == face and box == (0.0, 0.0, *face)
    if not fits:
        wide, high = (format(value, "g") for value in face)
        raise _broken(
            4,
            f'The <svg> element must have width="{wide}mm", height="{high}mm" and '
            f'viewBox="0 0 {wide} {high}" for the face this station engraves',
        )
    if root.attributes["data-engraving-profile"] != "1":
        raise _broken(4, 'The <svg> element\'s data-engraving-profile attribute is not "1"')


# ------------------------------------------- rules 5, 6 and 7: the root's children

_PATH_ATTRIBUTES = ("d", "fill-rule", "id")
_FILL_RULES = ("nonzero", "evenodd")


def _check_children(
    children: Sequence[_Element], stray_text: bool, limits: ProfileLimits
) -> list[_Element]:
    """Check everything below the root and return the paths in document order."""
    paths = []
    for element in children:
        name = _name(element.tag)
        if element.depth > 1:
            raise _broken(5, f"The file has a <{name}> inside another element; nothing may nest")
        if element.tag not in _CHILD_TAGS:
            origin = "" if element.tag.startswith(_SVG) else " from outside the SVG namespace"
            allowed = "only <path>, <title> and <desc> are allowed"
            raise _broken(5, f"The file contains a <{name}>{origin}; {allowed}")
        if element.tag == _PATH:
            paths.append(element)
        elif element.namespaces:
            raise _broken(5, f"The <{name}> element declares a namespace, which only <svg> may do")
    if stray_text:
        raise _broken(5, "The file has text outside a <title> or <desc>")
    if not paths:
        raise _broken(5, "The file has no <path> element")

    for path in paths:
        if path.namespaces:
            raise _broken(6, "A <path> declares a namespace, which only <svg> may do")
        for name in path.attributes:
            if name not in _PATH_ATTRIBUTES:
                allowed = "only d, fill-rule and id are allowed"
                raise _broken(6, f"A <path> has the attribute {_name(name)}; {allowed}")
        if "d" not in path.attributes:
            raise _broken(6, "A <path> has no d attribute")
        if path.attributes.get("fill-rule", "nonzero") not in _FILL_RULES:
            raise _broken(6, 'A <path> has a fill-rule that is neither "nonzero" nor "evenodd"')

    if len(paths) > limits.max_paths:
        raise _broken(7, f"The file has more than {limits.max_paths:,} paths")
    return paths


# ------------------------------------------------ rules 8, 9 and 10: the path data

# Sets of single characters, not strings: "" is "in" every string, and the reader below
# asks about the character at the end of the text, which is "".
_WHITE_SPACE = frozenset(" \t\n\r")
_COMMAND_LETTERS = frozenset("MLHVCQZz")
"""Rule 8: absolute commands only, and no smooth curves. z is the same command as Z: it has
no numbers to add up."""
_RELATIVE_LETTERS = frozenset("mlhvcq")
_SMOOTH_LETTERS = frozenset("STst")
_SMOOTH_CURVES = {"S": "C with both of its control points", "T": "Q with its control point"}
"""Rule 8 refuses S and T (and s and t), and says what to write instead."""
_ARC_LETTERS = frozenset("Aa")
_NUMBER_STARTS = frozenset("+-.0123456789")
_DIGITS = frozenset("0123456789")
_RUNS_ON = frozenset("+-.0123456789")
"""What may not stand right after a number: it would make two numbers with nothing between
them, such as "20-5" or "1.5.5" (rule 9 asks for white space or a comma)."""

_NUMBER = re.compile(r"[+-]?(?:([0-9]+)(?:\.([0-9]+))?|\.([0-9]+))(?:[eE][+-]?([0-9]+))?")
"""A number in SVG's grammar, read as far as it goes: an optional sign; digits, or
digits.digits, or .digits; an optional exponent. A decimal point must have a digit after
it. Rule 9 is far narrower; what this matches is then checked against it, so a number that
breaks the rule is refused and named for what is wrong with it, never read as two. The
groups are the digits before the decimal point, the digits after it (two groups, one for
each form) and the exponent's digits without its sign."""

_MOST_WHOLE_DIGITS = 3
"""Rule 9: the most digits before the decimal point, leading zeros included."""

_MOST_FRACTION_DIGITS = 3
"""Rule 9: the most digits after the decimal point, trailing zeros included. Three is a
0.001 mm grid, coarse enough that a browser never takes two coordinates for one."""

_WS = re.compile(r"[ \t\n\r]*")
_FAST_NUMBER = re.compile(r"-?[0-9]{1,3}(?:\.[0-9]{1,3})?(?![+-.0-9eE])")
"""Fast path for valid rule-9 numbers; any mismatch falls back to ``_NUMBER`` for diagnostics."""

_Step = tuple[str, tuple[Point, ...]]
"""One command with absolute coordinates, in one of five forms:
("M", (to,)), ("L", (to,)), ("Q", (control, to)), ("C", (control1, control2, to)) and
("Z", ())."""


class _PathText:
    """One path's ``d`` text and how far it has been read."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.position = 0
        self._len = len(text)

    def next_character(self) -> str:
        """The character at the reading position, or "" at the end of the text."""
        pos = self.position
        return self.text[pos] if pos < self._len else ""

    def skip_white_space(self) -> None:
        match = _WS.match(self.text, self.position)
        if match is not None:
            self.position = match.end()

    def skip_separator(self) -> bool:
        """Skip white space with at most one comma in it. True if there was a comma."""
        self.skip_white_space()
        pos = self.position
        if pos >= self._len or self.text[pos] != ",":
            return False
        self.position = pos + 1
        self.skip_white_space()
        return True

    def command_letter(self) -> str:
        """Read the command letter that must come next (rule 8)."""
        pos = self.position
        character = self.text[pos] if pos < self._len else ""
        if character in _COMMAND_LETTERS:
            self.position = pos + 1
            return character
        if character in _ARC_LETTERS:
            raise _broken(8, "A path has an arc command (A); arcs must be turned into curves first")
        if character in _SMOOTH_LETTERS:
            # Each S or T takes its first control point from the curve before it, so a chain
            # of them builds on every step's rounding (see the module notes).
            written_as = _SMOOTH_CURVES[character.upper()]
            if character in "st":
                raise _broken(
                    8,
                    f"A path has the relative smooth curve command {character}; write the "
                    f"curve as {written_as}, in absolute coordinates",
                )
            raise _broken(
                8,
                f"A path has the smooth curve command {character}; write the curve as {written_as}",
            )
        if character in _RELATIVE_LETTERS:
            # A browser adds relative steps up in single precision and the station in
            # double, so the preview could differ from the engraving (see the module notes).
            raise _broken(
                8,
                f"A path has the relative command {character}; only absolute commands are "
                f"allowed, so write it as {character.upper()} with absolute coordinates",
            )
        if character == ",":
            raise _broken(9, "A path has a comma that is not between two numbers")
        raise _broken(8, f"A path has {_shown(character)} where a command letter should be")

    def number(self, letter: str) -> float:
        """Read the number that must come next (rule 9).

        Accepted: an optional minus sign, 1 to 3 digits, and optionally a decimal point
        and 1 to 3 digits, followed by anything but a sign, a point or a digit. Anything
        else that SVG would read as a number is refused, named for what is wrong with it.
        """
        fast = _FAST_NUMBER.match(self.text, self.position)
        if fast is not None:
            self.position = fast.end()
            return float(fast.group())
        match = _NUMBER.match(self.text, self.position)
        if match is None:
            raise _broken(
                9,
                f"A path's {letter} command lacks a number, or has one not written as rule 9 asks",
            )
        whole, fraction, fraction_alone, exponent = match.groups()
        after = self.text[match.end() : match.end() + 1]
        if match.group().startswith("+"):
            raise _broken(9, 'A path has a number with a plus sign, such as "+5"; write it as "5"')
        if exponent is not None or after in ("e", "E"):
            raise _broken(
                9,
                'A path has a number with an exponent, such as "2e1"; write it as a plain '
                'decimal, such as "20"',
            )
        if fraction_alone is not None:
            raise _broken(
                9,
                'A path has a number that starts with a decimal point, such as ".5"; write it '
                'as "0.5"',
            )
        if after == "." and not _digit_at(self.text, match.end() + 1):
            # Chrome stops drawing a path at "20.", so the preview would show less.
            raise _broken(
                9,
                'A path has a number that ends in a decimal point, such as "20."; write it '
                'as "20" or "20.0"',
            )
        if len(whole) > _MOST_WHOLE_DIGITS:
            raise _broken(
                9,
                f"A path has a number with more than {_MOST_WHOLE_DIGITS} digits before the "
                "decimal point",
            )
        if fraction is not None and len(fraction) > _MOST_FRACTION_DIGITS:
            raise _broken(
                9,
                f"A path has a number with more than {_MOST_FRACTION_DIGITS} digits after the "
                "decimal point; coordinates are written to 0.001 mm",
            )
        if after in _RUNS_ON:
            raise _broken(
                9,
                'A path has two numbers with nothing between them, such as "20-5" or "1.5.5"; '
                "put a space or a comma between them",
            )
        self.position = match.end()
        return float(match.group())

    def next_number(self, letter: str) -> float:
        """Read another number of the same command, after whitespace or one comma."""
        self.skip_separator()
        return self.number(letter)

    def more_numbers_follow(self) -> bool:
        """After a command's numbers: True if the same command goes on with more numbers.

        Leaves the reading position on the next number, or on whatever comes instead.
        """
        comma = self.skip_separator()
        pos = self.position
        if pos < self._len and self.text[pos] in _NUMBER_STARTS:
            return True
        if comma:
            raise _broken(9, "A path has a comma that is not between two numbers")
        return False


def _digit_at(text: str, position: int) -> bool:
    """True if the character at ``position`` is one of the ten ASCII digits."""
    return text[position : position + 1] in _DIGITS


def _read_path_data(text: str) -> list[_Step]:
    """Read one ``d`` attribute into steps with absolute coordinates (rules 8, 9, 10).

    Every command is absolute and there are no smooth curves (rule 8), so each coordinate
    is a number of the file as it stands. Only H and V take the other coordinate from the
    point before them. Every command of the text gives exactly one step, so the number of
    steps is the number of commands, repeated ones included.
    """
    data = _PathText(text)
    steps: list[_Step] = []
    append = steps.append
    cx, cy = 0.0, 0.0
    in_subpath = False
    end = len(text)

    data.skip_white_space()
    while data.position < end:
        letter = data.command_letter()
        command = "Z" if letter == "z" else letter
        if command != "M" and not in_subpath:
            raise _broken(
                10, f"A path has a {letter} command where only a move may start a subpath"
            )

        if command == "Z":
            # Where Z leaves the pen does not matter: only an absolute move may follow.
            append(("Z", ()))
            in_subpath = False
            data.skip_white_space()
            continue

        data.skip_white_space()
        while True:
            if command == "M":
                cx = data.number(letter)
                cy = data.next_number(letter)
                append(("M", ((cx, cy),)))
                in_subpath = True
                command = "L"  # further pairs of numbers after a move are lines
            elif command == "L":
                cx = data.number(letter)
                cy = data.next_number(letter)
                append(("L", ((cx, cy),)))
            elif command == "H":
                cx = data.number(letter)
                append(("L", ((cx, cy),)))
            elif command == "V":
                cy = data.number(letter)
                append(("L", ((cx, cy),)))
            elif command == "C":
                x1 = data.number(letter)
                y1 = data.next_number(letter)
                x2 = data.next_number(letter)
                y2 = data.next_number(letter)
                cx = data.next_number(letter)
                cy = data.next_number(letter)
                append(("C", ((x1, y1), (x2, y2), (cx, cy))))
            else:  # "Q", the only command left
                x1 = data.number(letter)
                y1 = data.next_number(letter)
                cx = data.next_number(letter)
                cy = data.next_number(letter)
                append(("Q", ((x1, y1), (cx, cy))))

            if not data.more_numbers_follow():
                break
    return steps


# --------------------------------------------------- rule 11: flatten and check


def _trace(steps: Sequence[_Step], limits: ProfileLimits, points_left: int) -> list[list[Point]]:
    """Follow one path's steps into a list of points for each of its subpaths.

    Curves are flattened on the way. Every point made is checked against the engrave
    window (rule 11), including a lone move that draws nothing. Stops with an error as
    soon as more than ``points_left`` points have been made.
    """
    min_x, min_y, max_x, max_y = limits.engrave_window_mm
    tolerance = limits.flatten_tolerance_mm
    subpaths: list[list[Point]] = []
    current_subpath: list[Point] = []
    made = 0
    for kind, points in steps:
        if kind == "Z":
            # Every subpath is closed whether it says so or not (rule 10), and the reader
            # has made sure that only a move can follow.
            continue
        if kind in ("M", "L"):
            if kind == "M":
                current_subpath = []
                subpaths.append(current_subpath)
            made += 1
            if made > points_left:
                most = f"{limits.max_points:,}"
                raise _broken(
                    7, f"The artwork has more than {most} points once curves are flattened"
                )
            point = points[0]
            x, y = point
            if not (min_x <= x <= max_x and min_y <= y <= max_y):
                where = f"x {x:.6g}, y {y:.6g} mm"
                raise _broken(11, f"The artwork reaches {where}, outside the engrave window")
            current_subpath.append(point)
            continue

        new_points = _flatten(kind, current_subpath[-1], points, tolerance)
        made += len(new_points)
        if made > points_left:
            most = f"{limits.max_points:,}"
            raise _broken(7, f"The artwork has more than {most} points once curves are flattened")
        for x, y in new_points:
            # Written so that a NaN, which compares false with everything, is refused too.
            if not (min_x <= x <= max_x and min_y <= y <= max_y):
                where = f"x {x:.6g}, y {y:.6g} mm"
                raise _broken(11, f"The artwork reaches {where}, outside the engrave window")
        current_subpath.extend(new_points)
    return subpaths


def _flatten(kind: str, start: Point, points: tuple[Point, ...], tolerance: float) -> list[Point]:
    """The points of one curve after its start point, to within the tolerance."""
    try:
        if kind == "Q":
            control, end = points
            return flatten_quadratic(start, control, end, tolerance)
        control1, control2, end = points
        return flatten_cubic(start, control1, control2, end, tolerance)
    except ValueError as too_large:
        # The coordinates and the tolerance are known to be finite by now, which leaves
        # one reason: a curve that would need more than flatten.MAX_POINTS points.
        problem = "The artwork has a curve far too large to lie inside the engrave window"
        raise _broken(11, problem) from too_large


def _without_repeats(points: Sequence[Point]) -> tuple[Point, ...]:
    """A subpath's points as a ring: no point twice in a row, the first not repeated at the end.

    Only exact repeats are removed, which changes nothing about the shape.
    """
    iterator = iter(points)
    first = next(iterator)
    ring = [first]
    last = first
    for point in iterator:
        if point != last:
            ring.append(point)
            last = point
    while len(ring) > 1 and ring[-1] == first:
        ring.pop()
    return tuple(ring)


_FLAT_MM = 1e-9
"""A ring whose points are all within this distance of one straight line encloses nothing
(see ``_lies_on_one_line`` for which line).
Even along the whole face such a ring covers under 1e-6 mm2, which Region removes as a
sliver anyway. It is far above the rounding of curve points (about 1e-14 mm) and far
below anything drawn on purpose."""


def _lies_on_one_line(ring: Sequence[Point]) -> bool:
    """True if the ring cannot enclose any area: under 3 points, or all on one line.

    The line runs through the first point and the point farthest from it (the first such
    point, if several are as far). The ring is flat when every point lies within
    ``_FLAT_MM`` of that line.

    This is the only test of "zero area" made here. A ring that crosses itself, such as a
    bow tie, can have a signed area of zero and still be filled, so the area formula is no
    test at all. Whether a ring that is not flat ends up filling anything is for the fill
    rule to decide, in ``region.py``.

    The backend (``backend/src/profile.ts``) and the admin page (``profile.js``) repeat
    this test on the same points, so it uses only +, -, *, / and a square root, which
    every language rounds the same way; ``math.hypot`` is rounded differently from
    JavaScript's ``Math.hypot``. Change all three together.
    """
    if len(ring) < 3:
        return True
    ax, ay = ring[0]
    bx, by = ax, ay
    farthest = 0.0  # the squared distance of (bx, by) from the first point
    for px, py in ring:
        dx, dy = px - ax, py - ay
        squared = dx * dx + dy * dy
        if squared > farthest:
            bx, by, farthest = px, py, squared
    if farthest == 0.0:
        # Distinct points so close that their distance squared rounds to zero: far inside
        # 1e-9 mm of each other. Cannot happen inside the engrave window.
        return True
    length = math.sqrt(farthest)
    for px, py in ring:
        # The distance of the point from the line through a and b. With enormous
        # coordinates this can come out as infinity or NaN; neither is "<=" anything, so
        # the ring is then kept, which is the safe answer.
        distance = abs((bx - ax) * (py - ay) - (by - ay) * (px - ax)) / length
        if not distance <= _FLAT_MM:
            return False
    return True


# ------------------------------------------------------------------------ writing

_TITLE_ESCAPES = {"&": "&amp;", "<": "&lt;", ">": "&gt;"}


_GRID_NUMBER = re.compile(r"-?[0-9]{1,3}(?:\.[0-9]{1,3})?")
"""A number as rule 9 allows it in path data."""


def _three_decimals(value: float) -> str:
    """A finite value rounded to three decimals, without trailing zeros, and 0 for -0."""
    text = f"{value:.3f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def _number_text(value: float) -> str:
    """A coordinate as rule 9 asks: rounded to the 0.001 mm grid, with no trailing zeros,
    no exponent, no plus sign, and 0 for a value that rounds to -0."""
    if not math.isfinite(value):
        raise ValueError("every coordinate written to a profile file must be finite")
    text = _three_decimals(value)
    if not _GRID_NUMBER.fullmatch(text):
        raise ValueError(
            "every coordinate written to a profile file must round to a value from -999.999 "
            f"to 999.999, which {value!r} does not"
        )
    return text


def _ring_text(ring: Sequence[Point]) -> str:
    # One space between numbers, always: rule 9 does not let a minus sign separate them.
    points = [f"{_number_text(x)} {_number_text(y)}" for x, y in ring]
    return "M" + " L".join(points) + " Z"


def _face_size_text(value: float) -> str:
    if not (math.isfinite(value) and value > 0.0):
        raise ValueError("the face size must be a positive, finite number of millimetres")
    text = _three_decimals(value)
    if float(text) != value:
        raise ValueError("the face size must be writable exactly with three decimals")
    return text


def _title_text(title: str) -> str:
    """The title as XML text in pure ASCII."""
    pieces = []
    for character in title:
        code = ord(character)
        if character in _TITLE_ESCAPES:
            pieces.append(_TITLE_ESCAPES[character])
        elif 0x20 <= code < 0x7F:
            pieces.append(character)
        elif code < 0x20 or 0xD800 <= code <= 0xDFFF or code in (0xFFFE, 0xFFFF):
            raise ValueError(f"the title holds U+{code:04X}, which a profile file cannot hold")
        else:
            pieces.append(f"&#{code};")
    return "".join(pieces)
