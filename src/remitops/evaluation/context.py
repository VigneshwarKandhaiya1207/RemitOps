"""What an evaluation run reads besides its question sets: who asks, and what it asks about.

The reader is a role, not a person: an identity made here, not signed in, whose capabilities come
from the policy file as any user's do, and the database applies that role's rules. The corpus is
read as that reader: the generation, the active model, and how the stored documents were chunked.
"""

from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from remitops.core.db import Asker, as_user
from remitops.harness.decisions import effective
from remitops.harness.policy_file import load_policy
from remitops.identity.principal import Principal

_CORPUS = text(
    """
    SELECT (SELECT generation FROM remitops.corpus_state),
           m.model, m.dimensions
    FROM remitops.embedding_models m
    WHERE m.is_active
    """
)
_CHUNKING = text("SELECT DISTINCT chunking FROM remitops.documents ORDER BY chunking")


@dataclass(frozen=True)
class Corpus:
    generation: int
    model: str
    dimensions: int
    chunking: tuple[str, ...]  # the chunking keys of the documents the reader can read


def reader_for(role: str, policy_path: Path) -> tuple[Principal, frozenset[str]]:
    """The identity the questions are asked as, and its capabilities under the policy file."""
    policy = load_policy(policy_path).policy
    if role not in policy.roles:
        raise SystemExit(f"unknown role: {role}")
    reader = Principal(
        subject=f"evaluation-{role}",
        roles=frozenset({role}),
        teams=frozenset(),
        session_id="none",  # no session: nothing here is signed in
    )
    return reader, frozenset(effective(reader, None, policy).capabilities)


async def read_corpus(
    engine: AsyncEngine,
    reader: Asker,
    *,
    capabilities: AbstractSet[str],
    statement_timeout_ms: int,
) -> Corpus:
    async with as_user(
        engine, reader, capabilities=capabilities, statement_timeout_ms=statement_timeout_ms
    ) as connection:
        generation, model, dimensions = (await connection.execute(_CORPUS)).one()
        chunking = tuple(row[0] for row in await connection.execute(_CHUNKING))
    return Corpus(generation, model, dimensions, chunking)
