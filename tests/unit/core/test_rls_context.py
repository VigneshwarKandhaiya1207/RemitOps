"""Who is asking, as Postgres hears it: the settings every row-level security rule compares with.

Roles and teams reach Postgres as one comma-separated list, so a name containing a comma would
become two names. Such a name is refused, never trimmed or dropped: a request on behalf of an
identity the code cannot state exactly does not reach the database at all.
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


# --- The settings ------------------------------------------------------------------------------


def test_the_settings_name_the_user_their_roles_their_teams_and_the_time_limit() -> None:
    assert rls_settings(Asker(), statement_timeout_ms=15_000) == {
        "subject": "rhea-subject",
        "roles": "responder,viewer",
        "teams": "payments,storefront",
        "timeout": "15000ms",
    }


def test_roles_and_teams_are_always_in_the_same_order() -> None:
    # Sorted, so the same user always produces the same settings, whatever order the set gives.
    many = Asker(roles=frozenset({"viewer", "auditor", "responder"}))

    assert rls_settings(many, statement_timeout_ms=100)["roles"] == "auditor,responder,viewer"


def test_a_user_without_roles_or_teams_is_stated_as_having_none() -> None:
    # An empty list, which matches no rule; never a missing setting, which a rule might misread.
    settings = rls_settings(Asker(roles=frozenset(), teams=frozenset()), statement_timeout_ms=100)

    assert (settings["roles"], settings["teams"]) == ("", "")


@pytest.mark.parametrize(
    "asker",
    [
        Asker(subject=""),
        Asker(roles=frozenset({"responder,admin"})),
        Asker(teams=frozenset({"payments,platform"})),
        Asker(roles=frozenset({""})),
        Asker(teams=frozenset({""})),
    ],
    ids=["no-subject", "comma-in-a-role", "comma-in-a-team", "empty-role", "empty-team"],
)
def test_an_identity_that_cannot_be_stated_exactly_is_refused(asker: Asker) -> None:
    with pytest.raises(InvalidAskerError):
        rls_settings(asker, statement_timeout_ms=15_000)


def test_the_refusal_does_not_repeat_the_names() -> None:
    # Errors end up in logs; the offending value is not copied there.
    with pytest.raises(InvalidAskerError) as refused:
        rls_settings(Asker(teams=frozenset({"payments,platform"})), statement_timeout_ms=100)

    assert "payments" not in str(refused.value)


# --- The transaction ---------------------------------------------------------------------------


class NoDatabase:
    """An engine that fails the test if anything tries to connect."""

    def begin(self) -> AbstractAsyncContextManager[None]:
        raise AssertionError("connected to the database")


async def test_a_refused_identity_never_reaches_the_database() -> None:
    engine: Any = NoDatabase()

    with pytest.raises(InvalidAskerError):
        async with as_user(engine, Asker(subject=""), statement_timeout_ms=100):
            pass


# --- Who may open a transaction without saying who is asking ----------------------------------

# Each of these uses only tables without row-level security, or runs before anyone signs in.
# Adding a line here is a decision a reviewer must see, with its reason.
DIRECT = {
    "audit/log.py": 2,  # audit_log: append-only, no row-level security; reading is audit.read
    "audit/verify.py": 1,  # the verifier command, run by an operator
    "core/db.py": 1,  # as_user itself
    "core/db_bootstrap.py": 1,  # creates the roles, as the administrator
    "core/resources.py": 1,  # the readiness check: SELECT 1
    "harness/policy_versions.py": 1,  # policy_versions, recorded at deployment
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
