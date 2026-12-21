"""The policy's version history against a real Postgres.

Every decision will name the policy version it used, so a version must mean one set of rules for
good. The deployment records it, as the migrator; the running application may only read.
"""

from collections.abc import Callable, Iterator
from pathlib import Path

import psycopg
import pytest
import sqlalchemy
import yaml
from psycopg.rows import TupleRow
from pydantic import SecretStr

from remitops.core.db_bootstrap import APP_ROLE, MIGRATOR_ROLE, BootstrapSettings
from remitops.core.settings import Settings
from remitops.harness import policy_versions
from remitops.harness.policy_file import LoadedPolicy, PolicyError, load_policy
from remitops.harness.policy_versions import record_version
from tests.integration.conftest import APP_PASSWORD, MIGRATOR_PASSWORD, url_for
from tests.unit.harness.test_policy import valid

pytestmark = pytest.mark.integration

type Conn = psycopg.Connection[TupleRow]

Load = Callable[..., LoadedPolicy]
ALL = "SELECT version, fingerprint, content FROM remitops.policy_versions ORDER BY version"


@pytest.fixture
def load(tmp_path: Path) -> Load:
    def with_changes(**changes: object) -> LoadedPolicy:
        path = tmp_path / "policy.yaml"
        path.write_text(yaml.safe_dump(valid() | changes), encoding="utf-8")
        return load_policy(path)

    return with_changes


@pytest.fixture
def engine(migrated: BootstrapSettings) -> Iterator[sqlalchemy.Engine]:
    """Connections as the migrator, like the setup job's."""
    url = url_for(migrated, MIGRATOR_ROLE, MIGRATOR_PASSWORD)
    engine = sqlalchemy.create_engine(url, poolclass=sqlalchemy.NullPool)
    yield engine
    engine.dispose()


def record(engine: sqlalchemy.Engine, loaded: LoadedPolicy) -> bool:
    with engine.begin() as connection:
        return record_version(connection, loaded)


def test_a_new_version_is_recorded_with_its_rules(
    admin: Conn, engine: sqlalchemy.Engine, load: Load
) -> None:
    policy = load()

    assert record(engine, policy) is True

    assert admin.execute(ALL).fetchall() == [("2026-12-20.1", policy.fingerprint, policy.content)]


def test_deploying_the_same_policy_again_changes_nothing(
    admin: Conn, engine: sqlalchemy.Engine, load: Load
) -> None:
    record(engine, load())
    before = admin.execute("SELECT * FROM remitops.policy_versions").fetchall()

    assert record(engine, load()) is False

    assert admin.execute("SELECT * FROM remitops.policy_versions").fetchall() == before


def test_the_same_version_with_other_rules_is_refused(
    admin: Conn, engine: sqlalchemy.Engine, load: Load
) -> None:
    original = load()
    record(engine, original)
    changed = load(autonomy={"dev": "none", "staging": "none", "prod": "none"})

    with pytest.raises(PolicyError, match=r"2026-12-20\.1"):
        record(engine, changed)

    assert admin.execute(ALL).fetchall() == [
        ("2026-12-20.1", original.fingerprint, original.content)
    ]


def test_a_new_version_leaves_the_old_one_in_the_history(
    admin: Conn, engine: sqlalchemy.Engine, load: Load
) -> None:
    record(engine, load())

    # Also with the same rules: going back to earlier rules is a new version, too.
    assert record(engine, load(version="2026-12-21.1")) is True

    versions = [row[0] for row in admin.execute(ALL).fetchall()]
    assert versions == ["2026-12-20.1", "2026-12-21.1"]


def test_the_application_can_read_the_history_but_not_change_it(
    migrated: BootstrapSettings, engine: sqlalchemy.Engine, load: Load
) -> None:
    record(engine, load())

    with psycopg.connect(
        migrated.conninfo(), user=APP_ROLE, password=APP_PASSWORD, autocommit=True
    ) as app:
        for statement in (
            "INSERT INTO remitops.policy_versions (version, fingerprint, content)"
            " VALUES ('2026-12-22.1', '', '')",
            "UPDATE remitops.policy_versions SET content = '{}'",
            "DELETE FROM remitops.policy_versions",
            "TRUNCATE remitops.policy_versions",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app.execute(statement)

        assert len(app.execute(ALL).fetchall()) == 1


def test_the_database_refuses_rules_that_do_not_match_their_fingerprint(
    engine: sqlalchemy.Engine, load: Load
) -> None:
    policy = load()
    record(engine, policy)

    tamper = sqlalchemy.text("UPDATE remitops.policy_versions SET content = '{}'")
    with (
        engine.begin() as connection,
        pytest.raises(sqlalchemy.exc.IntegrityError, match="fingerprint"),
    ):
        connection.execute(tamper)


# --- The deployment step ---------------------------------------------------------------------


def test_the_deployment_records_the_policy_and_stops_if_its_version_was_reused(
    admin: Conn,
    migrated: BootstrapSettings,
    settings: Settings,
    load: Load,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = SecretStr(url_for(migrated, MIGRATOR_ROLE, MIGRATOR_PASSWORD))
    db = settings.db.model_copy(update={"migrator_url": url})
    deployed = settings.model_copy(update={"db": db, "policy_path": tmp_path / "policy.yaml"})
    monkeypatch.setattr(policy_versions, "get_settings", lambda: deployed)

    original = load()  # writes the file the deployment reads
    policy_versions.main()
    policy_versions.main()  # deploying again is fine

    load(autonomy={"dev": "none", "staging": "none", "prod": "none"})
    with pytest.raises(SystemExit) as stopped:
        policy_versions.main()

    assert stopped.value.code == 1
    assert admin.execute(ALL).fetchall() == [
        ("2026-12-20.1", original.fingerprint, original.content)
    ]
