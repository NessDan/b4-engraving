"""The station's parser against the shared profile vectors.

The backend keeps one list of files that the engraving profile accepts or rejects:
backend/test/fixtures/profile-vectors.json, written by make-profile-vectors.mjs beside it.
The Worker's checker and the admin page's checker are held to it, and so is this parser:
the same accept or reject on every file. Where they part, a file could pass the admin page
and then fail in the garage, or the other way round.

The list lives in the backend folder. The Raspberry Pi gets the station folder alone, so
there these tests are skipped, with that reason.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from laserstation.errors import ArtworkError
from laserstation.geometry.profile import parse_profile_svg

VECTORS_FILE = (
    Path(__file__).resolve().parents[3] / "backend" / "test" / "fixtures" / "profile-vectors.json"
)
NOT_HERE = (
    "the backend folder with the shared profile vectors is not next to the station folder "
    "(on the Raspberry Pi only the station is installed)"
)


def _vectors() -> list[dict]:
    if not VECTORS_FILE.is_file():
        return []
    return json.loads(VECTORS_FILE.read_text(encoding="ascii"))


VECTORS = _vectors()


def file_bytes(vector: dict) -> bytes:
    """The file a vector describes, as bytes: its text, encoded as UTF-8.

    A vector too big to store is a recipe: prefix, then repeat written `times` times, then
    suffix (as backend/test/fixtures/vectors.mjs builds it).
    """
    if "svg" in vector:
        text = vector["svg"]
    else:
        recipe = vector["recipe"]
        text = recipe["prefix"] + recipe["repeat"] * recipe["times"] + recipe["suffix"]
    return text.encode("utf-8")


@pytest.mark.skipif(not VECTORS_FILE.is_file(), reason=NOT_HERE)
def test_the_shared_vectors_are_there_and_cover_both_verdicts():
    assert len(VECTORS) > 100
    assert {vector["expect"] for vector in VECTORS} == {"accept", "reject"}
    assert len({vector["name"] for vector in VECTORS}) == len(VECTORS)


@pytest.mark.parametrize(
    "vector",
    VECTORS or [pytest.param(None, marks=pytest.mark.skip(reason=NOT_HERE))],
    ids=lambda vector: vector["name"] if vector else "no-vectors",
)
def test_the_station_gives_each_shared_vector_its_verdict(vector):
    data = file_bytes(vector)
    try:
        parse_profile_svg(data)
        verdict, said = "accept", ""
    except ArtworkError as refusal:
        verdict, said = "reject", f" The station said: {refusal}"

    assert verdict == vector["expect"], f"{vector['reason']}{said}"
