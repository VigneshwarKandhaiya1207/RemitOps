"""Ingesting a source against a real Postgres, as remitops_ingest, from a fake GitHub.

A run fetches the source at its pinned commit, then writes in one transaction, under one lock per
source: new files are added, changed ones get a new version, files gone are removed, the rest is
left alone. Owner team, classification and readers come from the registry, which setup wrote. The
audit entry is saved with the documents, or neither is.

A second run at the same commit therefore writes no document, and two runs at once write the
source once: the second waits for the lock, then finds nothing to change.

Each new or changed file is redacted, titled and chunked from the redacted text. Its chunks are
matched to the stored ones by the hash of their embedded text: a match keeps its row and ID, and
is moved only if its place changed; an unchanged row is never written (ADR-0005).
"""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx2
import psycopg
import pytest
import sqlalchemy
from psycopg.rows import TupleRow
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from remitops.core.db_bootstrap import INGEST_ROLE, MIGRATOR_ROLE, BootstrapSettings
from remitops.harness.redaction import load_redactor
from remitops.knowledge.chunking import ChunkLimits
from remitops.knowledge.github import FetchError, Limits
from remitops.knowledge.ingest import IngestError, Summary, ingest, lock_key
from remitops.knowledge.preparation import Preparer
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


DETECTORS = Path(__file__).parents[2] / "guardrails" / "redaction.yaml"
REDACTOR = load_redactor(DETECTORS)
PREPARER = Preparer(REDACTOR)  # the default limits, as the worker uses them
EACH_SECTION = Preparer(REDACTOR, ChunkLimits(merge_below_tokens=0))  # a chunk per section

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
    engine: AsyncEngine,
    fake: FakeGitHub,
    source: Source = SOURCE,
    preparer: Preparer = PREPARER,
    **options: Any,
) -> Summary:
    async with fake.client() as http:
        return await ingest(source, engine, http, preparer, **options)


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
        "storefront-runbooks",
        COMMIT,
        added=2,
        changed=0,
        removed=0,
        unchanged=0,
        skipped={},
        rechunked=0,
        chunks={"added": 2, "kept": 0, "removed": 0},
        redacted={},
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
                "rechunked": 0,
                "chunks": {"added": 1, "kept": 0, "removed": 0},
                "redacted": {},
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


# --- Chunks ------------------------------------------------------------------------------------

ARROW = " \u203a "  # the heading path's separator
CHECKOUT = (
    b"# Checkout\n\n## Meaning\n\nCheckout is failing.\n\n"
    b"## Diagnosis\n\nRead the logs.\n\n## Mitigation\n\nRestart the pods.\n"
)
PATH = "runbooks/checkout.md"


def chunks(admin: Conn, path: str = PATH) -> list[tuple[Any, ...]]:
    """A document's chunks in order: ordinal, id, heading path, heading text, content, hash."""
    return admin.execute(
        "SELECT c.ordinal, c.id, c.heading_path, c.heading_text, c.content, c.content_hash"
        " FROM remitops.chunks c JOIN remitops.documents d ON d.id = c.document_id"
        " WHERE d.path = %s ORDER BY c.ordinal",
        (path,),
    ).fetchall()


def ids(admin: Conn, path: str = PATH) -> dict[str, Any]:
    """Each chunk's id by its content."""
    return {row[4]: row[1] for row in chunks(admin, path)}


def versions(admin: Conn) -> dict[str, str]:
    """Each chunk's and document's row version: a row any statement wrote gets a new one."""
    rows = admin.execute(
        "SELECT id::text, xmin::text FROM remitops.chunks"
        " UNION ALL SELECT id::text, xmin::text FROM remitops.documents"
    ).fetchall()
    return dict(rows)


def keys(admin: Conn, path: str = PATH) -> tuple[Any, ...]:
    return (
        admin.execute(
            "SELECT chunking, redaction, version FROM remitops.documents WHERE path = %s", (path,)
        ).fetchone()
        or ()
    )


def checkout(text: bytes = CHECKOUT) -> FakeGitHub:
    return github({PATH: text, "runbooks/scale.md": SCALE})


async def test_each_section_becomes_a_chunk_hashed_over_its_embedded_text(
    admin: Conn, engine: AsyncEngine
) -> None:
    summary = await run(engine, checkout(), preparer=EACH_SECTION)

    rows = chunks(admin)
    expected = [
        ("Meaning", "Checkout is failing."),
        ("Diagnosis", "Read the logs."),
        ("Mitigation", "Restart the pods."),
    ]
    assert [(r[0], r[2], r[3], r[4]) for r in rows] == [
        (i, ["Checkout", heading], f"Checkout{ARROW}{heading}", content)
        for i, (heading, content) in enumerate(expected)
    ]
    for _, _, _, heading_text, content, content_hash in rows:
        embedded = f"{heading_text}\n\n{content}"
        assert content_hash == hashlib.sha256(embedded.encode()).hexdigest()
    assert keys(admin) == (EACH_SECTION.chunking, REDACTOR.version, 1)
    assert summary.chunks == {"added": 4, "kept": 0, "removed": 0}  # and one for scale.md


async def test_a_second_run_writes_no_row(admin: Conn, engine: AsyncEngine) -> None:
    await run(engine, checkout(), preparer=EACH_SECTION)
    before = versions(admin)

    summary = await run(engine, checkout(), preparer=EACH_SECTION)

    assert versions(admin) == before
    assert (summary.unchanged, summary.rechunked) == (2, 0)
    assert summary.chunks == {"added": 0, "kept": 0, "removed": 0}


async def test_editing_one_section_changes_only_its_chunk(admin: Conn, engine: AsyncEngine) -> None:
    await run(engine, checkout(), preparer=EACH_SECTION)
    before, first = versions(admin), ids(admin)

    edited = CHECKOUT.replace(b"Read the logs.", b"Read the kubelet logs.")
    summary = await run(engine, checkout(edited), preparer=EACH_SECTION)

    after = ids(admin)
    assert after["Checkout is failing."] == first["Checkout is failing."]
    assert after["Restart the pods."] == first["Restart the pods."]
    assert after["Read the kubelet logs."] not in first.values()
    for kept in ("Checkout is failing.", "Restart the pods."):  # not even rewritten
        assert versions(admin)[str(after[kept])] == before[str(after[kept])]
    scale = documents(admin)["runbooks/scale.md"][0]
    assert versions(admin)[str(scale)] == before[str(scale)]  # the other document is untouched
    assert keys(admin)[2] == 2  # the content changed: a new version
    assert summary.chunks == {"added": 1, "kept": 2, "removed": 1}


async def test_a_moved_section_keeps_its_chunk_at_its_new_place(
    admin: Conn, engine: AsyncEngine
) -> None:
    await run(engine, checkout(), preparer=EACH_SECTION)
    before, first = versions(admin), ids(admin)

    diagnosis = b"## Diagnosis\n\nRead the logs.\n\n"
    swapped = CHECKOUT.replace(diagnosis, b"") + b"\n" + diagnosis.rstrip() + b"\n"
    summary = await run(engine, checkout(swapped), preparer=EACH_SECTION)

    assert [row[4] for row in chunks(admin)] == [
        "Checkout is failing.",
        "Restart the pods.",
        "Read the logs.",
    ]
    assert ids(admin) == first  # the same rows, renumbered
    meaning = first["Checkout is failing."]
    assert versions(admin)[str(meaning)] == before[str(meaning)]  # did not move: not written
    assert summary.chunks == {"added": 0, "kept": 3, "removed": 0}


async def test_identical_sections_are_matched_in_order(admin: Conn, engine: AsyncEngine) -> None:
    twice = b"# D\n\n## Note\n\nCheck.\n\n## Other\n\nOther text.\n\n## Note\n\nCheck.\n"
    await run(engine, checkout(twice), preparer=EACH_SECTION)
    first_note, other, _ = (row[1] for row in chunks(admin))

    once = b"# D\n\n## Other\n\nOther text.\n\n## Note\n\nCheck.\n"
    summary = await run(engine, checkout(once), preparer=EACH_SECTION)

    assert [row[1] for row in chunks(admin)] == [other, first_note]
    assert summary.chunks == {"added": 0, "kept": 2, "removed": 1}


async def test_new_chunking_limits_chunk_every_document_again_without_a_new_version(
    admin: Conn, engine: AsyncEngine
) -> None:
    await run(engine, checkout(), preparer=EACH_SECTION)

    summary = await run(engine, checkout(), preparer=PREPARER)  # short sections merged

    assert [row[4] for row in chunks(admin)] == [
        "## Meaning\n\nCheckout is failing.\n\n## Diagnosis\n\nRead the logs.\n\n"
        "## Mitigation\n\nRestart the pods."
    ]
    assert keys(admin) == (PREPARER.chunking, REDACTOR.version, 1)
    assert (summary.changed, summary.rechunked, summary.unchanged) == (0, 2, 0)
    assert summary.chunks == {"added": 1, "kept": 1, "removed": 3}  # scale.md's chunk is kept


async def test_a_new_redaction_version_redacts_every_document_again(
    admin: Conn, engine: AsyncEngine, tmp_path: Path
) -> None:
    await run(engine, checkout(), preparer=EACH_SECTION)
    before, first = versions(admin), ids(admin)
    raised = tmp_path / "redaction.yaml"
    shipped = f'version: "{REDACTOR.version}"'
    text = DETECTORS.read_text(encoding="utf-8")
    assert shipped in text
    raised.write_text(text.replace(shipped, 'version: "next"'))
    redacted_again = Preparer(load_redactor(raised), ChunkLimits(merge_below_tokens=0))

    summary = await run(engine, checkout(), preparer=redacted_again)

    assert keys(admin) == (EACH_SECTION.chunking, "next", 1)
    assert ids(admin) == first
    for chunk_id in first.values():  # nothing to redact, so the chunks are kept as they are
        assert versions(admin)[str(chunk_id)] == before[str(chunk_id)]
    assert (summary.rechunked, summary.chunks) == (2, {"added": 0, "kept": 4, "removed": 0})


async def test_personal_data_is_never_stored_and_only_counted(
    admin: Conn, engine: AsyncEngine
) -> None:
    page = b"# Page jane.doe@acme.io\n\n## Step\n\nMail jane.doe@acme.io now.\n"

    summary = await run(engine, checkout(page))

    stored = admin.execute(
        "SELECT d.title, c.heading_path::text, c.heading_text, c.content FROM remitops.chunks c"
        " JOIN remitops.documents d ON d.id = c.document_id WHERE d.path = %s",
        (PATH,),
    ).fetchall()
    assert stored and "jane.doe" not in repr(stored)
    assert stored[0][0] == "Page [REDACTED:email]"
    assert summary.redacted == {"email": 2}
    assert audit(admin)[-1][2]["redacted"] == {"email": 2}


async def test_full_text_search_finds_headings_first(admin: Conn, engine: AsyncEngine) -> None:
    await run(engine, checkout(), preparer=EACH_SECTION)

    def found(query: str) -> int:
        row = admin.execute(
            "SELECT count(*) FROM remitops.chunks WHERE tsv @@ to_tsquery('english', %s)",
            (query,),
        ).fetchone()
        return int(row[0]) if row else 0

    # Headings are weighted A, content B: "diagnosis" is a heading, "logs" only content.
    assert (found("diagnosis:A"), found("logs:A"), found("logs:B")) == (1, 0, 1)


async def test_a_file_gone_from_the_folder_takes_its_chunks(
    admin: Conn, engine: AsyncEngine
) -> None:
    await run(engine, checkout(), preparer=EACH_SECTION)

    await run(engine, github({"runbooks/scale.md": SCALE}), preparer=EACH_SECTION)

    assert chunks(admin) == []


async def test_a_heading_text_that_differs_from_the_path_is_refused(
    admin: Conn, engine: AsyncEngine
) -> None:
    await run(engine, checkout(), preparer=EACH_SECTION)
    chunk_id = chunks(admin)[0][1]

    with pytest.raises(psycopg.errors.CheckViolation):
        admin.execute(
            "UPDATE remitops.chunks SET heading_text = 'Something else' WHERE id = %s",
            (chunk_id,),
        )


def test_a_chunks_place_is_checked_at_commit_only_when_asked(admin: Conn, migrated: Any) -> None:
    # Immediate for everyone, so a duplicate place is refused at once; deferrable, so ingestion
    # can renumber kept chunks inside its transaction.
    row = admin.execute(
        "SELECT condeferrable, condeferred FROM pg_constraint"
        " WHERE conname = 'chunks_document_ordinal'"
    ).fetchone()

    assert row == (True, False)
