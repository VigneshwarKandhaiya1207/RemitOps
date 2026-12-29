"""Which database errors are worth trying again, decided by SQLSTATE in code.

    if temporary(error): ...   # an outage: the task is retried later, a bounded number of times

Temporary: the connection was lost or refused (class 08), the server has too many connections
(53300), is shutting down or starting up (57P01, 57P02, 57P03), or ended the transaction to break
a serialization failure or a deadlock (40001, 40P01), or a lock was not granted in time (55P03).
Postgres rolls back the whole transaction in each case, so running it again is safe.

Anything else fails at once: a refused privilege, a check refusing a row, a broken statement, a
cancelled statement, a full disk, or a code not listed here. Trying again would only repeat it.

A connection that could not be made at all carries no SQLSTATE: psycopg reports a wrong password,
an unknown role and a server that does not answer alike, with the server's words only in the
message. Messages differ by version, language and pooler, so they are never read: such an error
counts as temporary, and the command that queues runs checks the login first.
"""

import psycopg
from sqlalchemy.exc import DBAPIError

TEMPORARY_CLASSES = frozenset({"08"})
TEMPORARY_CODES = frozenset({"53300", "57P01", "57P02", "57P03", "40001", "40P01", "55P03"})


def _driver_error(error: BaseException) -> psycopg.Error | None:
    """The psycopg error itself, or the one SQLAlchemy wraps."""
    found = error.orig if isinstance(error, DBAPIError) else error
    return found if isinstance(found, psycopg.Error) else None


def sqlstate(error: BaseException) -> str | None:
    """The error's SQLSTATE, or None if it has none or is not the database's."""
    found = _driver_error(error)
    return found.sqlstate if found is not None else None


def temporary(error: BaseException) -> bool:
    """Whether trying again later may succeed."""
    found = _driver_error(error)
    if found is None:
        return False
    code = found.sqlstate
    if code is None:  # no answer from the server, or a login it refused
        return isinstance(found, psycopg.OperationalError)
    return code[:2] in TEMPORARY_CLASSES or code in TEMPORARY_CODES
