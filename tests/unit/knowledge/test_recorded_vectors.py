"""The recording the search tests replay is complete and current (S2-8a).

Fails when a sample runbook, the chunker or a golden question changed since vectors.json was
recorded: run `uv run python -m tests.fixtures.retrieval.record` with the OpenAI key.
"""

import math

from remitops.knowledge.chunking import CHUNKER_VERSION
from tests.fixtures.retrieval.record import chunk_texts, golden, question_texts
from tests.unit.knowledge.recorded_embedder import decode, load, sha256


def test_the_recording_is_of_the_model_golden_yaml_names_and_the_current_chunker() -> None:
    recorded, wanted = load(), golden()

    assert (recorded["model"], recorded["dimensions"]) == (wanted["model"], wanted["dimensions"])
    assert recorded["chunker"] == CHUNKER_VERSION


def test_every_sample_chunk_and_every_golden_question_has_exactly_its_vector() -> None:
    recorded = load()

    assert set(recorded["documents"]) == {sha256(text) for text in chunk_texts()}
    assert set(recorded["queries"]) == {sha256(text) for text in question_texts()}


def test_every_vector_is_whole_finite_and_of_unit_length() -> None:
    # OpenAI's vectors are normalised: a vector of another length was not decoded right.
    recorded = load()

    for encoded in [*recorded["documents"].values(), *recorded["queries"].values()]:
        vector = decode(encoded)
        assert len(vector) == recorded["dimensions"]
        assert all(math.isfinite(value) for value in vector)
        assert math.isclose(math.sqrt(sum(value * value for value in vector)), 1.0, abs_tol=1e-3)
