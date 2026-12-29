"""Which database errors are worth trying again: decided by SQLSTATE, in code, never guessed.

A database that is down, restarting, out of connections or that ended a transaction to break a
deadlock may work a little later, so the task is retried. A refused privilege, a check refusing a
row or a broken statement will fail the same way every time, so the task fails at once. A code
not on the list fails at once too.

A connection that could not be made carries no SQLSTATE at all: psycopg reports a wrong password,
an unknown role and a server that does not answer alike. It is retried, a bounded number of
times; the command that queues runs checks the login first, so a wrong password shows at once.
"""

import psycopg
import pytest
import sqlalchemy.exc
from psycopg import errors

from remitops.core.db_errors import sqlstate, temporary

TEMPORARY = {
    "08000": "connection exception",
    "08003": "connection does not exist",
    "08006": "connection failure",
    "08001": "client unable to establish connection",
    "08004": "server rejected the connection",
    "53300": "too many connections",
    "57P01": "admin shutdown",
    "57P02": "crash shutdown",
    "57P03": "cannot connect now (starting up)",
    "40001": "serialization failure",
    "40P01": "deadlock detected",
    "55P03": "lock not available",
}

FOR_GOOD = {
    "42501": "insufficient privilege",
    "23514": "check violation",
    "23505": "unique violation",
    "23503": "foreign key violation",
    "42601": "syntax error",
    "42P01": "undefined table",
    "57014": "query canceled",
    "53100": "disk full",
    "28P01": "invalid password, if a server ever sends one after connecting",
    "XX000": "internal error",
}


def wrapped(error: Exception) -> sqlalchemy.exc.DBAPIError:
    """As SQLAlchemy raises it: the driver's error is the original."""
    return sqlalchemy.exc.DBAPIError("SELECT 1", None, error)


@pytest.mark.parametrize("code", TEMPORARY, ids=TEMPORARY.values())
def test_an_outage_is_temporary(code: str) -> None:
    error = errors.lookup(code)()

    assert (temporary(error), temporary(wrapped(error))) == (True, True)


@pytest.mark.parametrize("code", FOR_GOOD, ids=FOR_GOOD.values())
def test_anything_else_the_database_refuses_is_for_good(code: str) -> None:
    error = errors.lookup(code)()

    assert (temporary(error), temporary(wrapped(error))) == (False, False)


def test_a_connection_that_could_not_be_made_is_temporary() -> None:
    # What psycopg raises for a refused port, a wrong password or an unknown role alike.
    error = psycopg.OperationalError("connection failed")

    assert sqlstate(error) is None
    assert (temporary(error), temporary(wrapped(error))) == (True, True)


@pytest.mark.parametrize(
    "error",
    [
        psycopg.ProgrammingError("no SQLSTATE, and not about the connection"),
        psycopg.InterfaceError("the connection is closed, by this program"),
        ValueError("not from the database"),
        sqlalchemy.exc.ArgumentError("a malformed URL"),
    ],
    ids=["programming-error", "interface-error", "not-a-database-error", "sqlalchemy-only"],
)
def test_an_error_without_a_listed_sqlstate_is_for_good(error: Exception) -> None:
    assert temporary(error) is False


def test_the_sqlstate_is_read_through_sqlalchemy() -> None:
    assert sqlstate(wrapped(errors.lookup("53300")())) == "53300"
    assert sqlstate(errors.lookup("42501")()) == "42501"
    assert sqlstate(ValueError("x")) is None
