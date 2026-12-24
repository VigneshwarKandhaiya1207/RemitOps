"""Ingesting a source against a real Postgres, as remitops_ingest, from a fake GitHub.

A run fetches the source at its pinned commit, then writes in one transaction, under one lock per
source: new files are added, changed ones get a new version, files gone are removed, the rest is
left alone. Owner team, classification and readers come from the registry, which setup wrote. The
audit entry is saved with the documents, or neither is.

A second run at the same commit therefore writes no document, and two runs at once write the
source once: the second waits for the lock, then finds nothing to change.
"""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import psycopg
import pytest
import sqlalchemy
from psycopg.rows import TupleRow
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from remitops.core.db_bootstrap import INGEST_ROLE, MIGRATOR_ROLE, BootstrapSettings
from remitops.knowledge.github import FetchError, Limits
from remitops.knowledge.ingest import IngestError, Summary, ingest, lock_key
from remitops.knowledge.registry import sync_registry
from remitops.knowledge.sources import Source
from tests.integration.conftest import INGEST_PASSWORD, MIGRATOR_PASSWORD, url_for
from tests.unit.knowledge.fake_github import RAW, FakeGitHub

pytestmark = pytest.mark.integration

type Conn = psycopg.Connection[TupleRow]

REPOSITORY = "example-org/storefront-runbooks"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
SOURCE = Source.model_validate(
    {
        "name": "storefront-runbooks",
        "kind": "internal",  # no licence file to check
        "repository": REPOSITORY,
        "commit": COMMIT,
        "folder": "runbooks",
        "owner_team": "storefront",
        "classification": "internal",
        "readers": {"teams": ["storefront"], "roles": ["auditor"]},
    }
)


def declared(**changes: Any) -> Source:
    """The source with some fields changed, validated as the sources file is (model_copy is not)."""
    return Source.model_validate({**SOURCE.model_dump(), **changes})


RESTART = b"# Restart checkout\n\nRestart the pods one at a time.\n"
SCALE = b"# Scale checkout\n\nAdd two replicas.\n"


def github(files: dict[str, bytes] | None = None, commit: str = COMMIT) -> FakeGitHub:
    content = files if files is not None else {"runbooks/restart.md": RESTART}
    return FakeGitHub(REPOSITORY, commit, {"README.md": b"# Storefront\n", **content})


@pytest.fixture
def registered(admin: Conn, migrated: BootstrapSettings) -> BootstrapSettings:
    """The registry as setup writes it: as the migrator, from the reviewed sources."""
    register(migrated, SOURCE)
    return migrated


def register(settings: BootstrapSettings, source: Source) -> None:
    url = url_for(settings, MIGRATOR_ROLE, MIGRATOR_PASSWORD)
    engine = sqlalchemy.create_engine(url, poolclass=sqlalchemy.NullPool)
    try:
        with engine.begin() as connection:
            sync_registry(connection, [source])
    finally:
        engine.dispose()


@pytest.fixture
async def engine(registered: BootstrapSettings) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(
        url_for(registered, INGEST_ROLE, INGEST_PASSWORD), poolclass=sqlalchemy.NullPool
    )
    yield engine
    await engine.dispose()


async def run(
    engine: AsyncEngine, fake: FakeGitHub, source: Source = SOURCE, **options: Any
) -> Summary:
    async with fake.client() as http:
        return await ingest(source, engine, http, **options)


def documents(admin: Conn) -> dict[str, tuple[Any, ...]]:
    # As the test administrator, a superuser, so not subject to row-level security.
    rows = admin.execute(
        "SELECT path, id, title, owner_team, classification, version, content_hash, updated_at"
        " FROM remitops.documents"
    ).fetchall()
    return {row[0]: row[1:] for row in rows}


def readers(admin: Conn, path: str) -> set[tuple[str, str]]:
    rows = admin.execute(
        "SELECT a.grantee_type, a.grantee FROM remitops.document_acl a"
        " JOIN remitops.documents d ON d.id = a.document_id WHERE d.path = %s",
        (path,),
    ).fetchall()
    return {(row[0], row[1]) for row in rows}


def audit(admin: Conn) -> list[tuple[str, str | None, Any]]:
    rows = admin.execute(
        "SELECT event, subject, details FROM remitops.audit_log ORDER BY id"
    ).fetchall()
    return [(event, subject, json.loads(details)) for event, subject, details in rows]


def counts(summary: Summary) -> tuple[int, int, int, int]:
    return (summary.added, summary.changed, summary.removed, summary.unchanged)


# --- A run -------------------------------------------------------------------------------------


async def test_the_first_run_writes_each_file_with_the_registrys_owner_and_readers(
    admin: Conn, engine: AsyncEngine
) -> None:
    files = {"runbooks/restart.md": RESTART, "runbooks/scale.md": SCALE}

    summary = await run(engine, github(files))

    written = documents(admin)
    assert set(written) == {"runbooks/restart.md", "runbooks/scale.md"}
    (_, title, owner, classification, version, _, _) = written["runbooks/restart.md"]
    assert (title, owner, classification, version) == (
        "Restart checkout",
        "storefront",
        "internal",
        1,
    )
    for path in written:
        assert readers(admin, path) == {("team", "storefront"), ("role", "auditor")}
    assert summary == Summary(
        "storefront-runbooks", COMMIT, added=2, changed=0, removed=0, unchanged=0, skipped={}
    )


async def test_the_audit_entry_records_the_counts_and_nothing_from_the_files(
    admin: Conn, engine: AsyncEngine
) -> None:
    files = {"runbooks/restart.md": RESTART, "runbooks/latin1.md": b"caf\xe9\n"}

    await run(engine, github(files))

    assert audit(admin) == [
        (
            "knowledge.ingested",
            None,  # the system, not a person
            {
                "source": "storefront-runbooks",
                "commit": COMMIT,
                "added": 1,
                "changed": 0,
                "removed": 0,
                "unchanged": 0,
                "skipped": {"not_utf8": 1},
            },
        )
    ]


async def test_a_second_run_writes_no_document(admin: Conn, engine: AsyncEngine) -> None:
    await run(engine, github())
    before = documents(admin)

    summary = await run(engine, github())

    assert documents(admin) == before  # the same ids, versions and times
    assert counts(summary) == (0, 0, 0, 1)
    assert [event for event, _, _ in audit(admin)] == ["knowledge.ingested"] * 2


async def test_a_changed_file_gets_a_new_version_and_keeps_its_document(
    admin: Conn, engine: AsyncEngine
) -> None:
    await run(engine, github())
    (document, *_) = documents(admin)["runbooks/restart.md"]
    edited = b"# Restart checkout safely\n\nDrain first, then restart the pods one at a time.\n"

    summary = await run(engine, github({"runbooks/restart.md": edited}))

    (same, title, _, _, version, content_hash, _) = documents(admin)["runbooks/restart.md"]
    assert (same, title, version) == (document, "Restart checkout safely", 2)
    assert content_hash == hashlib.sha256(edited).hexdigest()
    assert readers(admin, "runbooks/restart.md") == {("team", "storefront"), ("role", "auditor")}
    assert counts(summary) == (0, 1, 0, 0)


async def test_a_file_gone_from_the_folder_is_removed_with_who_may_read_it(
    admin: Conn, engine: AsyncEngine
) -> None:
    await run(engine, github({"runbooks/restart.md": RESTART, "runbooks/scale.md": SCALE}))

    summary = await run(engine, github({"runbooks/restart.md": RESTART}))

    assert set(documents(admin)) == {"runbooks/restart.md"}
    assert admin.execute("SELECT count(*) FROM remitops.document_acl").fetchone() == (2,)
    assert counts(summary) == (0, 0, 1, 1)


async def test_two_runs_at_once_write_the_source_once(admin: Conn, engine: AsyncEngine) -> None:
    # Two deliveries of the same task: the second waits for the lock, then finds nothing to do.
    first, second = await asyncio.gather(run(engine, github()), run(engine, github()))

    assert sorted([counts(first), counts(second)]) == [(0, 0, 0, 1), (1, 0, 0, 0)]
    assert set(documents(admin)) == {"runbooks/restart.md"}


# --- Refused runs: nothing is written ----------------------------------------------------------


async def test_a_source_busy_for_too_long_is_tried_again_later(
    admin: Conn, engine: AsyncEngine, registered: BootstrapSettings
) -> None:
    with psycopg.connect(registered.conninfo()) as holder:  # a run that does not finish
        holder.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock_key(SOURCE),))

        with pytest.raises(IngestError) as busy:
            await run(engine, github(), lock_timeout_ms=200)

    assert busy.value.temporary is True
    assert documents(admin) == {}
    assert audit(admin) == []


@pytest.mark.parametrize(
    "changes",
    [
        {"commit": "fedcba9876543210fedcba9876543210fedcba98"},
        {"folder": "playbooks"},
        {"owner_team": "payments"},
        {"classification": "confidential"},
        {"readers": {"teams": ["storefront", "payments"]}},
    ],
    ids=[
        "another-commit",
        "another-folder",
        "another-owner",
        "another-classification",
        "more-readers",
    ],
)
async def test_a_source_that_differs_from_the_registry_is_refused_for_good(
    admin: Conn, engine: AsyncEngine, changes: dict[str, Any]
) -> None:
    # The image's sources file and the database disagree: a broken deployment, not ours to guess.
    image = declared(**changes)
    fake = github(commit=image.commit) if "commit" in changes else github()
    if "folder" in changes:
        fake = github({"playbooks/restart.md": RESTART})

    with pytest.raises(IngestError) as refused:
        await run(engine, fake, image)

    assert refused.value.temporary is False
    assert documents(admin) == {}
    assert audit(admin) == []


async def test_a_source_the_registry_does_not_hold_is_refused_for_good(
    admin: Conn, engine: AsyncEngine
) -> None:
    unregistered = declared(name="payments-runbooks")

    with pytest.raises(IngestError) as refused:
        await run(engine, github(), unregistered)

    assert refused.value.temporary is False
    assert documents(admin) == {}


async def test_a_source_the_fetcher_refuses_is_recorded_and_writes_nothing(
    admin: Conn, engine: AsyncEngine
) -> None:
    with pytest.raises(FetchError) as refused:
        await run(engine, github({"runbooks/notes.txt": b"no Markdown here\n"}))

    assert refused.value.temporary is False
    assert documents(admin) == {}
    assert audit(admin) == [
        (
            "knowledge.refused",
            None,
            {"source": "storefront-runbooks", "commit": COMMIT, "reason": str(refused.value)},
        )
    ]


async def test_a_fetch_that_may_work_later_records_nothing(
    admin: Conn, engine: AsyncEngine
) -> None:
    fake = github()
    fake.replies[f"{RAW}/"] = lambda request: httpx2.Response(503)

    with pytest.raises(FetchError) as failed:
        await run(engine, fake)

    assert failed.value.temporary is True  # retried by the task, so not worth an entry each time
    assert documents(admin) == {}
    assert audit(admin) == []


async def test_the_fetch_limits_are_the_fetchers(admin: Conn, engine: AsyncEngine) -> None:
    files = {"runbooks/restart.md": RESTART, "runbooks/scale.md": SCALE}

    with pytest.raises(FetchError):
        await run(engine, github(files), limits=Limits(max_files=1))

    assert documents(admin) == {}
