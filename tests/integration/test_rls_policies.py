"""The row-level security rules, for every demo user, against a real Postgres.

A user reads a document when an access entry names one of their teams, one of their roles or
them, and when the policy lets them read runbooks at all: Postgres is told what effective() allows,
so an admin who also holds another role reads nothing, as in the code. A chunk is readable when
its document is. Of the access entries, a user sees only those that name them.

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
        admin.execute(
            "INSERT INTO remitops.chunks"
            " (document_id, ordinal, heading_text, content, content_hash)"
            " VALUES (%s, 0, '', %s, repeat('0', 64))",
            (document[0], f"The text of {title}."),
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
    ],
    ids=["add-a-chunk", "change-a-document", "delete-chunks", "grant-access", "remove-access"],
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
