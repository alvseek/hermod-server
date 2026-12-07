"""The coding index row: Munnin's shared conformance vectors, run against Hermod's own copy.

`tests/conformance/reasoning_index_vectors.json` is a byte-for-byte copy of Munnin's file. Both
repositories pin its sha256, so the two servers cannot derive a rule's name or conclusion
differently without one of them failing; changing a vector is a deliberate edit in both.
"""

from __future__ import annotations

import hashlib
import json
import pathlib

import pytest

from hermod.business_services.awakening_service import _coding_index_row
from hermod.data_entities.awakening import CodingPattern

#: sha256 of the shared artifact — the same value Munnin's test pins.
VECTORS_SHA256 = "a92065bc8e3bb2389cad27f8d0399da77431e1c04e8f9b0345e5e33bf12be7d7"
VECTORS_PATH = pathlib.Path(__file__).resolve().parent / "conformance" / (
    "reasoning_index_vectors.json"
)

VECTORS = json.loads(VECTORS_PATH.read_text(encoding="utf-8"))["vectors"]


def test_artifact_checksum_is_pinned() -> None:
    assert hashlib.sha256(VECTORS_PATH.read_bytes()).hexdigest() == VECTORS_SHA256


@pytest.mark.parametrize("vector", VECTORS, ids=[v["name"] for v in VECTORS])
def test_vector(vector: dict) -> None:
    record = vector["record"]
    row = _coding_index_row(
        CodingPattern(uuid=record["uuid"], title=record["title"], full_content=record["content"])
    )
    assert row == vector["expected"]
