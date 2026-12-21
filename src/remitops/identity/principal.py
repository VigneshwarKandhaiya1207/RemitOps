"""Who a request acts for. Everything that decides what is allowed starts from a Principal."""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Principal:
    """The signed-in user, taken from the session and from nowhere else.

    Holds no tokens: routes and tools need to know who is asking, never the credentials.
    """

    subject: str
    roles: frozenset[str]
    teams: frozenset[str]
    session_id: str = field(repr=False)
