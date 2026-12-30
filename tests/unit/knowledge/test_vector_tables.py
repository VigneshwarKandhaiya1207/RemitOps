"""The statements that make a model's vectors table (S2-7c), without a database.

Every model's table is made by vector_tables.create(): what the statements do is checked against
Postgres in tests/integration/test_switch_model.py, which also checks that the table they make
is the same, column for column and rule for rule, as the one migration 0013 wrote by hand.
"""

import pytest

from remitops.knowledge.vector_tables import create, drop

LARGE = "embeddings_text_embedding_3_large_1536"


def test_the_table_has_one_vector_per_chunk_of_exactly_its_dimensions() -> None:
    sql = "\n".join(create(LARGE, 1536))

    assert f"CREATE TABLE remitops.{LARGE}" in sql
    assert "embedding extensions.vector(1536) NOT NULL" in sql
    assert f"CONSTRAINT {LARGE}_chunk_fkey FOREIGN KEY (document_id, chunk_id)" in sql
    assert "REFERENCES remitops.chunks (document_id, id) ON DELETE CASCADE" in sql
    assert "USING hnsw (embedding extensions.vector_cosine_ops)" in sql


def test_row_level_security_is_forced_and_ingestion_may_never_update_a_vector() -> None:
    statements = create(LARGE, 1536)

    assert f"ALTER TABLE remitops.{LARGE} FORCE ROW LEVEL SECURITY" in statements
    assert f"GRANT SELECT, INSERT, DELETE ON remitops.{LARGE} TO remitops_ingest" in statements
    assert f"REVOKE INSERT, UPDATE, DELETE ON remitops.{LARGE} FROM remitops_app" in statements
    assert not any("GRANT UPDATE" in statement for statement in statements)


@pytest.mark.parametrize(
    "table",
    ["chunks", "embeddings", "embeddings_x; DROP TABLE remitops.chunks", "Embeddings_Large", ""],
)
def test_a_name_that_is_not_a_plain_embeddings_name_is_refused(table: str) -> None:
    with pytest.raises(ValueError, match="table"):
        create(table, 1536)
    with pytest.raises(ValueError, match="table"):
        drop(table)


def test_a_name_whose_derived_names_fit_postgres_limit_is_taken() -> None:
    # 52 characters plus "_chunk_fkey" is 63, the most Postgres keeps.
    table = "embeddings_" + "x" * 41

    assert len(table) == 52
    assert create(table, 1536)


def test_a_name_postgres_would_shorten_in_a_derived_name_is_refused() -> None:
    # One more and Postgres would cut the foreign key's name, silently, so that it no longer
    # names its table: what migration 0014's first version did for the large model.
    with pytest.raises(ValueError, match="over 52"):
        create("embeddings_" + "x" * 42, 1536)


@pytest.mark.parametrize("dimensions", [0, -1, 2001, 3072])
def test_dimensions_hnsw_cannot_index_are_refused(dimensions: int) -> None:
    # pgvector's HNSW indexes at most 2,000 dimensions.
    with pytest.raises(ValueError, match="dimensions"):
        create(LARGE, dimensions)


def test_dropping_removes_only_the_table() -> None:
    assert drop(LARGE) == (f"DROP TABLE remitops.{LARGE}",)
