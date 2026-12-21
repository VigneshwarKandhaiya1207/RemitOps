"""The history of policy versions: a version means one set of rules, for good.

Every decision names the policy version it used. A deployment records its version here before the
new API starts, as the database role that owns the schema. The application's role can only read.

Usage:  python -m remitops.harness.policy_versions
"""

import structlog
from sqlalchemy import Connection, create_engine, pool, text

from remitops.core.logging import configure_logging
from remitops.core.settings import get_settings
from remitops.harness.policy_file import LoadedPolicy, PolicyError, load_policy

CONNECT_TIMEOUT_SECONDS = 10

log = structlog.get_logger(__name__)

# DO NOTHING rather than a check first: two deployments at the same moment cannot both insert.
_RECORD = text(
    "INSERT INTO remitops.policy_versions (version, fingerprint, content)"
    " VALUES (:version, :fingerprint, :content)"
    " ON CONFLICT (version) DO NOTHING RETURNING version"
)
_RECORDED = text("SELECT fingerprint FROM remitops.policy_versions WHERE version = :version")


def record_version(connection: Connection, loaded: LoadedPolicy) -> bool:
    """Add this version to the history. True if it is new, False if it was already recorded.

    Raises PolicyError if the version was recorded with other rules.
    """
    version = loaded.policy.version
    row = {"version": version, "fingerprint": loaded.fingerprint, "content": loaded.content}
    if connection.execute(_RECORD, row).first() is not None:
        return True
    recorded = connection.execute(_RECORDED, {"version": version}).scalar_one()
    if recorded != loaded.fingerprint:
        raise PolicyError(
            f"policy version {version} was already used for other rules: give the changed policy"
            " a new version"
        )
    return False


def main() -> None:
    """Check the policy and record its version, or stop the deployment."""
    settings = get_settings()
    try:
        loaded = load_policy(settings.policy_path)
        engine = create_engine(
            settings.db.require_migrator_url().get_secret_value(),
            poolclass=pool.NullPool,
            connect_args={"connect_timeout": CONNECT_TIMEOUT_SECONDS},
        )
        try:
            with engine.begin() as connection:
                new = record_version(connection, loaded)
        finally:
            engine.dispose()
    except PolicyError as error:
        log.error("policy refused", reason=str(error))
        raise SystemExit(1) from None
    log.info(
        "policy version recorded" if new else "policy version already recorded",
        version=loaded.policy.version,
        fingerprint=loaded.fingerprint,
    )


if __name__ == "__main__":
    configure_logging("INFO")
    main()
