"""Switching the active embedding model (S2-7c, ADR-0008).

Usage:  python -m remitops.knowledge.switch_model <model> <dimensions>

A model is switched to only once its table holds a vector for every chunk. A migration registers
it inactive with its own table; the embed job fills that table while the settings name it, and
search keeps reading the active model's. Then this command, run by an operator:

1. As the migrator, which alone writes the registry: reads the registry with its rows locked,
   refuses a model that is not registered or is already active, and locks chunks and the new
   table in SHARE mode. No ingestion can add or remove a chunk, and no vector can be added or
   removed, until the switch ends; a writer already at work makes it give up within its lock
   timeout, as busy, with nothing changed.
2. As remitops_ingest, in a read-only transaction inside that window: counts the chunks and those
   without a vector in the new table. The migrator cannot read either (row-level security,
   S2-1). With no chunks, or any without a vector, the switch is refused and nothing changes.
3. As the migrator, in the same transaction as step 1: moves the active flag (the old model off,
   then the new one on, so at most one is ever active) and writes knowledge.model_switched.

The old table is kept, so switching back is the same command, and dropping one is a migration's
job. A chunk too long for the new model has no vector in its table, so it blocks the switch: a
model that cannot embed the whole corpus does not become active.
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence
from dataclasses import dataclass

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from remitops.audit.log import append
from remitops.core.db_errors import sqlstate, temporary
from remitops.core.logging import configure_logging
from remitops.core.settings import get_settings
from remitops.knowledge.vector_tables import checked

CONNECT_TIMEOUT_SECONDS = 10
LOCK_TIMEOUT_MS = 5000
LOCK_NOT_AVAILABLE = "55P03"

log = structlog.get_logger(__name__)


class SwitchError(Exception):
    """The switch was refused or failed. Nothing was changed."""

    def __init__(self, message: str, *, temporary: bool = False) -> None:
        super().__init__(message)
        self.temporary = temporary


@dataclass(frozen=True)
class Switched:
    from_model: str
    from_dimensions: int
    to_model: str
    to_dimensions: int
    chunks: int  # every one has a vector in the new model's table


_LOCK_TIMEOUT = text("SELECT set_config('lock_timeout', :value, true)")
_REGISTRY = text(
    "SELECT id, model, dimensions, table_name, is_active FROM remitops.embedding_models"
    " ORDER BY id FOR UPDATE"
)
_LOCK_CHUNKS = text("LOCK TABLE remitops.chunks IN SHARE MODE")
_READ_ONLY = text("SET TRANSACTION READ ONLY")
_DEACTIVATE = text("UPDATE remitops.embedding_models SET is_active = false WHERE is_active")
_ACTIVATE = text("UPDATE remitops.embedding_models SET is_active = true WHERE id = :id")


async def switch_model(
    migrator_engine: AsyncEngine,
    reader_engine: AsyncEngine,
    model: str,
    dimensions: int,
    *,
    lock_timeout_ms: int = LOCK_TIMEOUT_MS,
) -> Switched:
    """Make the model active if its table is complete. Raises SwitchError otherwise."""
    try:
        async with migrator_engine.begin() as connection:
            await connection.execute(_LOCK_TIMEOUT, {"value": f"{int(lock_timeout_ms)}ms"})
            rows = (await connection.execute(_REGISTRY)).all()
            current = [row for row in rows if row.is_active]
            matches = [row for row in rows if (row.model, row.dimensions) == (model, dimensions)]
            if not matches:
                raise SwitchError(f"{model} at {dimensions} dimensions is not registered")
            if len(matches) > 1:
                raise SwitchError(f"{model} at {dimensions} dimensions is registered twice")
            target = matches[0]
            if target.is_active:
                raise SwitchError(f"{model} at {dimensions} dimensions is already active")
            if len(current) != 1:
                raise SwitchError(f"{len(current)} models are active: one is expected")
            try:
                table = checked(target.table_name)  # it goes into SQL as an identifier
            except ValueError as error:
                raise SwitchError(f"the registered table: {error}") from None

            await connection.execute(_LOCK_CHUNKS)
            await connection.execute(text(f"LOCK TABLE remitops.{table} IN SHARE MODE"))
            chunks, missing = await _count(reader_engine, table)
            if chunks == 0:
                raise SwitchError("there are no chunks: ingest the sources before switching")
            if missing:
                raise SwitchError(
                    f"{missing} of {chunks} chunks have no vector for {model} at"
                    f" {dimensions} dimensions: run the embed job with it in the settings first"
                )

            await connection.execute(_DEACTIVATE)
            await connection.execute(_ACTIVATE, {"id": target.id})
            switched = Switched(
                from_model=current[0].model,
                from_dimensions=current[0].dimensions,
                to_model=model,
                to_dimensions=dimensions,
                chunks=chunks,
            )
            await append(
                connection,
                "knowledge.model_switched",
                None,
                from_model=switched.from_model,
                from_dimensions=switched.from_dimensions,
                to_model=switched.to_model,
                to_dimensions=switched.to_dimensions,
                chunks=switched.chunks,
            )
    except DBAPIError as error:
        if sqlstate(error) == LOCK_NOT_AVAILABLE:
            raise SwitchError(
                "busy: an ingestion or embed run is writing; try again when it ends",
                temporary=True,
            ) from error
        found = type(error.orig).__name__ if error.orig is not None else type(error).__name__
        # The type and the code only: the database's message may quote a row.
        raise SwitchError(
            f"the database failed ({found}, SQLSTATE {sqlstate(error) or 'none'})",
            temporary=temporary(error),
        ) from error
    return switched


async def _count(reader_engine: AsyncEngine, table: str) -> tuple[int, int]:
    """Chunks, and those without a vector in the table, read as the ingest role."""
    async with reader_engine.begin() as connection:
        await connection.execute(_READ_ONLY)
        row = (
            await connection.execute(
                text(
                    "SELECT count(*), count(*) FILTER (WHERE NOT EXISTS"  # noqa: S608
                    f" (SELECT 1 FROM remitops.{table} e WHERE e.chunk_id = c.id))"
                    " FROM remitops.chunks c"
                )
            )
        ).one()
    return int(row[0]), int(row[1])


def _positive(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a whole number") from None
    if number < 1:
        raise argparse.ArgumentTypeError(f"{value} is not a positive number of dimensions")
    return number


def _model(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("the model name is empty")
    return value


def parse_args(argv: Sequence[str]) -> tuple[str, int]:
    """The model and its dimensions. Anything else exits with status 2, as argparse does."""
    parser = argparse.ArgumentParser(
        prog="python -m remitops.knowledge.switch_model",
        description="Make a registered embedding model active once its table is complete.",
    )
    parser.add_argument("model", type=_model)
    parser.add_argument("dimensions", type=_positive)
    arguments = parser.parse_args(list(argv))
    return arguments.model, arguments.dimensions


def _engine(url: str) -> AsyncEngine:
    return create_async_engine(
        url,
        poolclass=NullPool,
        connect_args={"prepare_threshold": None, "connect_timeout": CONNECT_TIMEOUT_SECONDS},
    )


async def _main(model: str, dimensions: int) -> Switched:
    settings = get_settings()
    migrator = _engine(settings.db.require_migrator_url().get_secret_value())
    reader = _engine(settings.db.require_ingest_url().get_secret_value())
    try:
        return await switch_model(migrator, reader, model, dimensions)
    finally:
        await migrator.dispose()
        await reader.dispose()


def main(argv: Sequence[str]) -> None:
    model, dimensions = parse_args(argv)
    try:
        switched = asyncio.run(_main(model, dimensions))
    except SwitchError as error:
        log.error("model_switch_refused", reason=str(error), temporary=error.temporary)
        raise SystemExit(1) from None
    log.info(
        "model_switched",
        from_model=switched.from_model,
        from_dimensions=switched.from_dimensions,
        to_model=switched.to_model,
        to_dimensions=switched.to_dimensions,
        chunks=switched.chunks,
    )


if __name__ == "__main__":
    configure_logging("INFO")
    main(sys.argv[1:])
