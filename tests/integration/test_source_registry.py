"""The registry of sources against a real Postgres: setup writes sources.yaml into the database.

The registry is what the database checks ingestion against, so it must match the reviewed file
exactly, and nothing else may write it. It is written as the migrator, in one transaction.

- A new commit changes the source in place: its documents stay, and ingestion compares them.
- New readers, owner team or classification replace the source, and its documents go with it.
  The documents were written for the old access, and the migrator cannot change them (row-level
  security), so they are removed and the next ingestion writes them again under the new access.
- A source gone from the file is removed, with its documents.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
import sqlalchemy
import yaml
from psycopg.rows import TupleRow

from remitops.core.db_bootstrap import MIGRATOR_ROLE, BootstrapSettings
from remitops.knowledge.registry import Changes, register
from remitops.knowledge.sources import SourcesError, load_sources
from tests.integration.conftest import MIGRATOR_PASSWORD, url_for
from tests.integration.test_knowledge_tables import HASH

pytestmark = pytest.mark.integration

type Conn = psycopg.Connection[TupleRow]

ROOT = Path(__file__).resolve().parents[2]
COMMIT = "0123456789abcdef0123456789abcdef01234567"
NEXT_COMMIT = "fedcba9876543210fedcba9876543210fedcba98"


def entry(name: str, **changes: Any) -> dict[str, Any]:
    return {
        "name": name,
        "kind": "internal",
        "repository": f"example-org/{name}",
        "commit": COMMIT,
        "folder": "runbooks",
        "owner_team": "storefront",
        "classification": "internal",
        "readers": {"teams": ["storefront"], "roles": ["auditor"]},
        **changes,
    }


@pytest.fixture
def migrator(admin: Conn, migrated: BootstrapSettings) -> Iterator[sqlalchemy.Engine]:
    url = url_for(migrated, MIGRATOR_ROLE, MIGRATOR_PASSWORD)
    engine = sqlalchemy.create_engine(url, poolclass=sqlalchemy.NullPool)
    yield engine
    engine.dispose()


@pytest.fixture
def write(tmp_path: Path) -> Any:
    def to_file(*entries: dict[str, Any]) -> Path:
        path = tmp_path / "sources.yaml"
        path.write_text(yaml.safe_dump({"sources": list(entries)}), encoding="utf-8")
        return path

    return to_file


def sources(admin: Conn) -> dict[str, tuple[Any, ...]]:
    rows = admin.execute(
        "SELECT name, id, kind, url, licence, revision, owner_team, classification"
        " FROM remitops.sources"
    ).fetchall()
    return {row[0]: row[1:] for row in rows}


def readers(admin: Conn, name: str) -> set[tuple[str, str]]:
    rows = admin.execute(
        "SELECT r.grantee_type, r.grantee FROM remitops.source_readers r"
        " JOIN remitops.sources s ON s.id = r.source_id WHERE s.name = %s",
        (name,),
    ).fetchall()
    return {(row[0], row[1]) for row in rows}


def add_document(admin: Conn, name: str) -> None:
    # As the test administrator, a superuser, so not subject to row-level security.
    admin.execute(
        "INSERT INTO remitops.documents"
        " (source_id, path, title, classification, owner_team, content_hash)"
        " SELECT id, 'runbooks/a.md', 'A', classification, owner_team, %s"
        " FROM remitops.sources WHERE name = %s",
        (HASH, name),
    )


def documents(admin: Conn, name: str) -> int:
    row = admin.execute(
        "SELECT count(*) FROM remitops.documents d JOIN remitops.sources s ON s.id = d.source_id"
        " WHERE s.name = %s",
        (name,),
    ).fetchone()
    assert row is not None
    return int(row[0])


# --- Writing the file into the database --------------------------------------------------------


def test_the_first_run_writes_every_source_and_its_readers(
    admin: Conn, migrator: sqlalchemy.Engine, write: Any
) -> None:
    changes = register(migrator, write(entry("storefront-runbooks")))

    (_, kind, url, licence, revision, owner, classification) = sources(admin)["storefront-runbooks"]
    assert (kind, licence, revision, owner, classification) == (
        "internal",
        None,
        COMMIT,
        "storefront",
        "internal",
    )
    assert url == f"https://github.com/example-org/storefront-runbooks/tree/{COMMIT}/runbooks"
    assert readers(admin, "storefront-runbooks") == {("team", "storefront"), ("role", "auditor")}
    assert changes == Changes(added=("storefront-runbooks",))


def test_the_real_sources_file_is_written_as_reviewed(
    admin: Conn, migrator: sqlalchemy.Engine
) -> None:
    path = ROOT / "sources" / "sources.yaml"

    register(migrator, path)

    written = sources(admin)
    for source in load_sources(path):
        (_, kind, url, licence, revision, owner, classification) = written[source.name]
        assert (kind, url, revision) == ("open_source", source.url, source.commit)
        assert licence == source.licence
        assert (owner, classification) == (source.owner_team, source.classification)
        assert readers(admin, source.name) == source.acl
    assert set(written) == {source.name for source in load_sources(path)}


def test_a_second_run_changes_nothing(admin: Conn, migrator: sqlalchemy.Engine, write: Any) -> None:
    path = write(entry("storefront-runbooks"), entry("payments-runbooks", owner_team="payments"))
    register(migrator, path)
    before = sources(admin)
    add_document(admin, "storefront-runbooks")

    changes = register(migrator, path)

    assert changes == Changes()
    assert sources(admin) == before
    assert documents(admin, "storefront-runbooks") == 1


def test_a_new_commit_changes_the_source_in_place_and_keeps_its_documents(
    admin: Conn, migrator: sqlalchemy.Engine, write: Any
) -> None:
    register(migrator, write(entry("storefront-runbooks")))
    before = sources(admin)["storefront-runbooks"]
    add_document(admin, "storefront-runbooks")

    changes = register(migrator, write(entry("storefront-runbooks", commit=NEXT_COMMIT)))

    after = sources(admin)["storefront-runbooks"]
    assert after[0] == before[0]  # the same source
    assert after[4] == NEXT_COMMIT
    assert documents(admin, "storefront-runbooks") == 1
    assert changes == Changes(updated=("storefront-runbooks",))


@pytest.mark.parametrize(
    "changed",
    [
        {"readers": {"teams": ["storefront", "payments"]}},
        {"readers": {"teams": ["storefront"]}},
        {"owner_team": "payments"},
        {"classification": "confidential"},
    ],
    ids=["a-reader-added", "a-reader-removed", "another-owner", "another-classification"],
)
def test_new_access_replaces_the_source_and_removes_its_documents(
    admin: Conn, migrator: sqlalchemy.Engine, write: Any, changed: dict[str, Any]
) -> None:
    # Documents written for the old access must not stay readable under it.
    register(migrator, write(entry("storefront-runbooks")))
    add_document(admin, "storefront-runbooks")

    changes = register(migrator, write(entry("storefront-runbooks", **changed)))

    assert documents(admin, "storefront-runbooks") == 0
    (expected,) = load_sources(write(entry("storefront-runbooks", **changed)))
    assert readers(admin, "storefront-runbooks") == expected.acl
    assert changes == Changes(replaced=("storefront-runbooks",))


def test_a_source_gone_from_the_file_is_removed_with_its_documents(
    admin: Conn, migrator: sqlalchemy.Engine, write: Any
) -> None:
    register(migrator, write(entry("storefront-runbooks"), entry("payments-runbooks")))
    add_document(admin, "storefront-runbooks")
    add_document(admin, "payments-runbooks")

    changes = register(migrator, write(entry("payments-runbooks")))

    assert set(sources(admin)) == {"payments-runbooks"}
    assert documents(admin, "payments-runbooks") == 1
    assert admin.execute("SELECT count(*) FROM remitops.source_readers").fetchone() == (2,)
    assert changes == Changes(removed=("storefront-runbooks",))


def test_a_file_that_does_not_load_changes_nothing(
    admin: Conn, migrator: sqlalchemy.Engine, write: Any
) -> None:
    register(migrator, write(entry("storefront-runbooks")))
    before = sources(admin)
    broken = write(entry("storefront-runbooks", commit="main"))

    with pytest.raises(SourcesError):
        register(migrator, broken)

    assert sources(admin) == before
