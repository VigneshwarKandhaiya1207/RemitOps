"""The row-level security rules, for every demo user, against a real Postgres.

A user reads a document when an access entry names one of their teams, one of their roles or
them, and when the policy lets them read runbooks at all: Postgres is told what effective() allows,
so an admin who also holds another role reads nothing, as in the code. A chunk, a section, a code
unit, a link between them and a chunk's embedding are readable when their document is. Of the
access entries, a user sees only those that name them.

The demo users are the realm's, with their roles and teams. What each may read is written out in
full, never computed the way the rules compute it.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import TupleRow
from sqlalchemy import exc, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from remitops.core.db import as_user
from remitops.core.db_bootstrap import APP_ROLE, BootstrapSettings
from remitops.harness.decisions import effective
from remitops.harness.policy_file import load_policy
from remitops.identity.principal import Principal
from tests.integration.conftest import APP_PASSWORD, url_for

pytestmark = pytest.mark.integration

POLICY = load_policy(Path(__file__).resolve().parents[2] / "policy" / "policy.yaml").policy
TIMEOUT_MS = 15_000
HASH = "b" * 64
VECTORS = "remitops.embeddings_text_embedding_3_small"  # the active model's table (0013)
LARGE = "remitops.embeddings_text_embedding_3_large_1536"  # a registered, inactive model (0014)


def user(name: str, roles: set[str], teams: set[str]) -> Principal:
    return Principal(
        subject=f"{name}-subject",
        roles=frozenset(roles),
        teams=frozenset(teams),
        session_id="not-used",
    )


USERS = {
    "vera.viewer": user("vera", {"viewer"}, {"payments"}),
    "rhea.responder": user("rhea", {"responder"}, {"payments"}),
    "sam.responder": user("sam", {"responder"}, {"storefront"}),
    "owen.owner": user("owen", {"service_owner"}, {"payments"}),
    "cora.approver": user("cora", {"change_approver"}, {"platform"}),
    "aria.auditor": user("aria", {"auditor"}, set()),
    "adam.admin": user("adam", {"admin"}, set()),
}

# Each document and who may read it. "nobody" has no access entry at all.
CORPUS = {
    "payments-runbook": [("team", "payments")],
    "storefront-runbook": [("team", "storefront")],
    "platform-runbook": [("team", "platform")],
    "shared-runbook": [("team", "payments"), ("team", "storefront")],
    "audit-guide": [("role", "auditor")],
    "owner-handbook": [("role", "service_owner")],
    "rhea-notes": [("principal", "rhea-subject")],
    "nobody": [],
}

READS = {
    "vera.viewer": {"payments-runbook", "shared-runbook"},
    "rhea.responder": {"payments-runbook", "shared-runbook", "rhea-notes"},
    "sam.responder": {"storefront-runbook", "shared-runbook"},
    "owen.owner": {"payments-runbook", "shared-runbook", "owner-handbook"},
    "cora.approver": {"platform-runbook"},
    "aria.auditor": {"audit-guide"},
    "adam.admin": set(),  # admin may not read runbooks
}


@pytest.fixture
async def engine(
    admin: psycopg.Connection[TupleRow], migrated: BootstrapSettings
) -> AsyncIterator[AsyncEngine]:
    source = admin.execute(
        "INSERT INTO remitops.sources (name, kind, url, owner_team, classification)"
        " VALUES ('demo', 'internal', 'https://git.example.com/runbooks', 'platform', 'internal')"
        " RETURNING id"
    ).fetchone()
    assert source is not None
    for title, entries in CORPUS.items():
        document = admin.execute(
            "INSERT INTO remitops.documents"
            " (source_id, path, title, classification, owner_team, content_hash)"
            " VALUES (%s, %s, %s, 'internal', 'platform', %s) RETURNING id",
            (source[0], f"{title}.md", title, HASH),
        ).fetchone()
        assert document is not None
        for grantee_type, grantee in entries:
            admin.execute(
                "INSERT INTO remitops.document_acl (document_id, grantee_type, grantee)"
                " VALUES (%s, %s, %s)",
                (document[0], grantee_type, grantee),
            )
        chunk = admin.execute(
            "INSERT INTO remitops.chunks"
            " (document_id, ordinal, heading_text, content, content_hash)"
            " VALUES (%s, 0, '', %s, repeat('0', 64)) RETURNING id",
            (document[0], f"The text of {title}."),
        ).fetchone()
        section = admin.execute(
            "INSERT INTO remitops.sections"
            " (document_id, ordinal, heading_text, content, content_hash)"
            " VALUES (%s, 0, '', %s, repeat('1', 64)) RETURNING id",
            (document[0], f"The section of {title}."),
        ).fetchone()
        assert chunk is not None and section is not None
        unit = admin.execute(
            "INSERT INTO remitops.code_units (document_id, section_id, ordinal, code, content_hash)"
            " VALUES (%s, %s, 0, %s, repeat('2', 64)) RETURNING id",
            (document[0], section[0], f"The code of {title}."),
        ).fetchone()
        assert unit is not None
        admin.execute(
            "INSERT INTO remitops.chunk_sections (document_id, chunk_id, section_id)"
            " VALUES (%s, %s, %s)",
            (document[0], chunk[0], section[0]),
        )
        admin.execute(
            "INSERT INTO remitops.chunk_code_units"
            " (document_id, chunk_id, code_unit_id, part, parts) VALUES (%s, %s, %s, 1, 1)",
            (document[0], chunk[0], unit[0]),
        )
        for table in (VECTORS, LARGE):
            admin.execute(
                f"INSERT INTO {table} (document_id, chunk_id, embedding)"  # noqa: S608
                " VALUES (%s, %s, array_fill(0.01, ARRAY[1536])::extensions.vector)",
                (document[0], chunk[0]),
            )
    engine = create_async_engine(url_for(migrated, APP_ROLE, APP_PASSWORD))
    yield engine
    await engine.dispose()


async def titles(engine: AsyncEngine, person: Principal, query: str) -> set[str]:
    capabilities = effective(person, None, POLICY).capabilities
    async with as_user(
        engine, person, capabilities=capabilities, statement_timeout_ms=TIMEOUT_MS
    ) as connection:
        return {row[0] for row in await connection.execute(text(query))}


# --- Reading --------------------------------------------------------------------------------


@pytest.mark.parametrize("name", USERS)
async def test_each_demo_user_reads_exactly_their_documents(engine: AsyncEngine, name: str) -> None:
    found = await titles(engine, USERS[name], "SELECT title FROM remitops.documents")

    assert found == READS[name]


@pytest.mark.parametrize("name", USERS)
async def test_each_demo_user_reads_exactly_the_chunks_of_their_documents(
    engine: AsyncEngine, name: str
) -> None:
    found = await titles(engine, USERS[name], "SELECT content FROM remitops.chunks")

    assert found == {f"The text of {title}." for title in READS[name]}


# What each query returns for one document; a user must read it for exactly their documents.
PARTS = {
    "sections": ("SELECT content FROM remitops.sections", "The section of {}."),
    "code_units": ("SELECT code FROM remitops.code_units", "The code of {}."),
    "chunk_sections": (
        "SELECT s.content FROM remitops.chunk_sections l"
        " JOIN remitops.sections s ON s.id = l.section_id",
        "The section of {}.",
    ),
    "chunk_code_units": (
        "SELECT u.code FROM remitops.chunk_code_units l"
        " JOIN remitops.code_units u ON u.id = l.code_unit_id",
        "The code of {}.",
    ),
    # The link rows themselves, without a join that row-level security would filter anyway.
    "links_alone": (
        "SELECT document_id::text FROM remitops.chunk_sections"
        " UNION ALL SELECT document_id::text FROM remitops.chunk_code_units",
        None,
    ),
    # A chunk's embedding, read alone: one per document here.
    "embeddings": (f"SELECT document_id::text FROM {VECTORS}", None),  # noqa: S608
    # The same rules on every model's table, active or not: one per document here too.
    "embeddings_inactive_model": (f"SELECT document_id::text FROM {LARGE}", None),  # noqa: S608
}


@pytest.mark.parametrize("part", PARTS)
@pytest.mark.parametrize("name", USERS)
async def test_each_demo_user_reads_exactly_the_sections_code_and_links_of_their_documents(
    engine: AsyncEngine, name: str, part: str
) -> None:
    query, shape = PARTS[part]

    found = await titles(engine, USERS[name], query)

    if shape is None:  # rows read alone, each naming its document by ID
        ids = await titles(engine, USERS[name], "SELECT id::text FROM remitops.documents")
        assert found == ids and len(ids) == len(READS[name])
    else:
        assert found == {shape.format(title) for title in READS[name]}


async def test_an_admin_who_also_responds_still_reads_nothing(engine: AsyncEngine) -> None:
    # Postgres sees the payments team and the responder role, both named by access entries, but
    # effective() removes runbook.read from an admin, and Postgres applies the same result.
    both = user("adam", {"admin", "responder"}, {"payments"})

    assert await titles(engine, both, "SELECT title FROM remitops.documents") == set()


async def test_without_runbook_read_a_named_user_reads_nothing(engine: AsyncEngine) -> None:
    # As for an agent whose ceiling leaves out runbook.read: access entries alone are not enough.
    async with as_user(
        engine, USERS["rhea.responder"], capabilities=frozenset(), statement_timeout_ms=TIMEOUT_MS
    ) as connection:
        documents = await connection.execute(text("SELECT count(*) FROM remitops.documents"))
        chunks = await connection.execute(text("SELECT count(*) FROM remitops.chunks"))
        assert (documents.scalar_one(), chunks.scalar_one()) == (0, 0)


async def test_a_user_sees_only_the_access_entries_that_name_them(engine: AsyncEngine) -> None:
    # Rhea learns that payments may read the shared runbook, not that storefront may too.
    found = await titles(
        engine,
        USERS["rhea.responder"],
        "SELECT d.title || ' ' || a.grantee_type || ':' || a.grantee"
        " FROM remitops.document_acl a JOIN remitops.documents d ON d.id = a.document_id",
    )

    assert found == {
        "payments-runbook team:payments",
        "shared-runbook team:payments",
        "rhea-notes principal:rhea-subject",
    }


# --- Writing --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO remitops.chunks (document_id, ordinal, content)"
        " SELECT id, 1, 'planted' FROM remitops.documents",
        "UPDATE remitops.documents SET title = 'changed'",
        "DELETE FROM remitops.chunks",
        "INSERT INTO remitops.document_acl (document_id, grantee_type, grantee)"
        " SELECT id, 'team', 'storefront' FROM remitops.documents",
        "DELETE FROM remitops.document_acl",
        "INSERT INTO remitops.sections (document_id, ordinal, heading_text, content, content_hash)"
        " SELECT id, 1, '', 'planted', repeat('1', 64) FROM remitops.documents",
        "UPDATE remitops.code_units SET code = 'planted'",
        "DELETE FROM remitops.code_units",
        "INSERT INTO remitops.chunk_sections (document_id, chunk_id, section_id)"
        " SELECT c.document_id, c.id, s.id FROM remitops.chunks c, remitops.sections s",
        "DELETE FROM remitops.chunk_code_units",
        f"INSERT INTO {VECTORS} (document_id, chunk_id, embedding)"  # noqa: S608
        " SELECT document_id, id, array_fill(0.5, ARRAY[1536])::extensions.vector"
        " FROM remitops.chunks",
        f"DELETE FROM {VECTORS}",  # noqa: S608
        f"INSERT INTO {LARGE} (document_id, chunk_id, embedding)"  # noqa: S608
        " SELECT document_id, id, array_fill(0.5, ARRAY[1536])::extensions.vector"
        " FROM remitops.chunks",
        f"DELETE FROM {LARGE}",  # noqa: S608
    ],
    ids=[
        "add-a-chunk",
        "change-a-document",
        "delete-chunks",
        "grant-access",
        "remove-access",
        "add-a-section",
        "change-code",
        "delete-code",
        "add-a-link",
        "remove-a-link",
        "plant-an-embedding",
        "remove-embeddings",
        "plant-an-inactive-models-embedding",
        "remove-an-inactive-models-embeddings",
    ],
)
async def test_the_application_cannot_change_what_it_may_read(
    engine: AsyncEngine, statement: str
) -> None:
    # Who may write is decided with ingestion (S2-5). Until then, nobody but the migrator does.
    rhea = USERS["rhea.responder"]
    with pytest.raises(exc.ProgrammingError) as refused:
        async with as_user(
            engine,
            rhea,
            capabilities=effective(rhea, None, POLICY).capabilities,
            statement_timeout_ms=TIMEOUT_MS,
        ) as connection:
            await connection.execute(text(statement))

    assert isinstance(refused.value.orig, psycopg.errors.InsufficientPrivilege)
