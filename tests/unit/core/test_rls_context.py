"""Who is asking, as Postgres hears it: the settings every row-level security rule compares with.

Roles, teams and capabilities reach Postgres as comma-separated lists, so a name containing a
comma would become two names. Such a name is refused, never trimmed or dropped: a request on
behalf of an identity the code cannot state exactly does not reach the database at all.
"""

import ast
from collections import Counter
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from remitops.core.db import InvalidAskerError, as_user, rls_settings

SRC = Path(__file__).resolve().parents[3] / "src" / "remitops"


@dataclass(frozen=True)
class Asker:
    subject: str = "rhea-subject"
    roles: frozenset[str] = field(default_factory=lambda: frozenset({"responder", "viewer"}))
    teams: frozenset[str] = field(default_factory=lambda: frozenset({"storefront", "payments"}))


# What effective() allows: computed from the policy by the caller, and passed alongside the user.
CAPABILITIES = frozenset({"runbook.read", "chat.use"})


# --- The settings ------------------------------------------------------------------------------


def test_the_settings_name_the_user_what_they_may_do_and_the_time_limit() -> None:
    assert rls_settings(Asker(), capabilities=CAPABILITIES, statement_timeout_ms=15_000) == {
        "subject": "rhea-subject",
        "roles": "responder,viewer",
        "teams": "payments,storefront",
        "capabilities": "chat.use,runbook.read",
        "timeout": "15000ms",
    }


def test_roles_and_teams_are_always_in_the_same_order() -> None:
    # Sorted, so the same user always produces the same settings, whatever order the set gives.
    many = Asker(roles=frozenset({"viewer", "auditor", "responder"}))

    settings = rls_settings(many, capabilities=CAPABILITIES, statement_timeout_ms=100)

    assert settings["roles"] == "auditor,responder,viewer"


def test_a_user_without_roles_teams_or_capabilities_is_stated_as_having_none() -> None:
    # An empty list, which matches no rule; never a missing setting, which a rule might misread.
    nobody = Asker(roles=frozenset(), teams=frozenset())

    settings = rls_settings(nobody, capabilities=frozenset(), statement_timeout_ms=100)

    assert (settings["roles"], settings["teams"], settings["capabilities"]) == ("", "", "")


@pytest.mark.parametrize(
    ("asker", "capabilities"),
    [
        (Asker(subject=""), CAPABILITIES),
        (Asker(roles=frozenset({"responder,admin"})), CAPABILITIES),
        (Asker(teams=frozenset({"payments,platform"})), CAPABILITIES),
        (Asker(roles=frozenset({""})), CAPABILITIES),
        (Asker(teams=frozenset({""})), CAPABILITIES),
        (Asker(), frozenset({"runbook.read,audit.read"})),
        (Asker(), frozenset({""})),
    ],
    ids=[
        "no-subject",
        "comma-in-a-role",
        "comma-in-a-team",
        "empty-role",
        "empty-team",
        "comma-in-a-capability",
        "empty-capability",
    ],
)
def test_an_identity_that_cannot_be_stated_exactly_is_refused(
    asker: Asker, capabilities: frozenset[str]
) -> None:
    with pytest.raises(InvalidAskerError):
        rls_settings(asker, capabilities=capabilities, statement_timeout_ms=15_000)


def test_the_refusal_does_not_repeat_the_names() -> None:
    # Errors end up in logs; the offending value is not copied there.
    with pytest.raises(InvalidAskerError) as refused:
        rls_settings(
            Asker(teams=frozenset({"payments,platform"})),
            capabilities=CAPABILITIES,
            statement_timeout_ms=100,
        )

    assert "payments" not in str(refused.value)


# --- The transaction ---------------------------------------------------------------------------


class NoDatabase:
    """An engine that fails the test if anything tries to connect."""

    def begin(self) -> AbstractAsyncContextManager[None]:
        raise AssertionError("connected to the database")


async def test_a_refused_identity_never_reaches_the_database() -> None:
    engine: Any = NoDatabase()

    with pytest.raises(InvalidAskerError):
        async with as_user(
            engine, Asker(subject=""), capabilities=CAPABILITIES, statement_timeout_ms=100
        ):
            pass


# --- Who may open a transaction without saying who is asking ----------------------------------

# Each of these uses only tables without row-level security, or runs before anyone signs in.
# Adding a line here is a decision a reviewer must see, with its reason.
DIRECT = {
    "audit/log.py": 2,  # audit_log: append-only, no row-level security; reading is audit.read
    "audit/verify.py": 1,  # the verifier command, run by an operator
    "core/db.py": 1,  # as_user itself
    "core/db_bootstrap.py": 1,  # creates the roles, as the administrator
    # The Data API boundary check (S2-15), as the administrator: reads the catalog in a
    # read-only transaction that is always rolled back.
    "core/data_api_boundary.py": 1,
    "core/resources.py": 1,  # the readiness check: SELECT 1
    "harness/policy_versions.py": 1,  # policy_versions, recorded at deployment
    # sources and source_readers, written at deployment as the migrator. A removed source takes
    # its documents with it through foreign keys, never through a statement here.
    "knowledge/registry.py": 1,
    # As remitops_ingest, which reads every row through its own rules: the stored blob hashes
    # before the fetch (read only), a run's documents and its audit entry, and an audit entry
    # alone when the fetcher refuses a source.
    "knowledge/ingest.py": 3,
    # As remitops_ingest, embedding a source's chunks (S2-7b): the active model and the chunks
    # without a vector (read only), each batch's vectors, and the run's audit entry. No model
    # call is made inside any of them.
    "knowledge/embed.py": 3,
    # The chunking sweep (S2-14b), as remitops_ingest in the isolated remitops_eval database
    # only: ingestion's own write of a source downloaded once, the same transaction ingest opens.
    "evaluation/sweep.py": 1,
    # Switching the active embedding model (S2-7c): the migrator's transaction locks chunks and
    # the new table against writes, moves the flag and audits it; inside it, a read-only
    # transaction as remitops_ingest counts the chunks without a vector, which the migrator
    # cannot read.
    "knowledge/switch_model.py": 2,
    # The command that queues runs logs in once as remitops_ingest and runs SELECT 1, reading no
    # table, so a wrong password stops it before any run is queued (S2-6j).
    "workers/ingest.py": 1,
}


def direct_connections() -> Counter[str]:
    found: Counter[str] = Counter()
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"begin", "connect"}
                and ast.unparse(node.func.value).endswith(("engine", "psycopg"))
            ):
                found[path.relative_to(SRC).as_posix()] += 1
    return found


def test_every_direct_database_connection_is_on_the_list() -> None:
    # Exact, both ways: a new direct connection fails, and so does a list entry no longer needed.
    assert direct_connections() == Counter(DIRECT)
