"""The Data API boundary (S2-15, AUTHZ-10, ADR-0003): nothing in remitops is reachable by the
roles Supabase's Data API and GraphQL connect as.

Those roles are anon, authenticated and service_role; PUBLIC is checked with them, as every role
holds what it is granted. Read from Postgres's own catalog, each of these is a finding:

- USAGE or CREATE on the remitops schema;
- any privilege on a table, view, materialized view, foreign table or sequence, or on a column;
- EXECUTE on a function;
- a default privilege that would give them what is created later: in the schema, or everywhere
  for the schema's owner, who creates every object in it (Postgres lets PUBLIC execute new
  functions unless the owner's global default says otherwise, so a missing one is a finding too).

Each API role is then tried as itself, where the connecting user may become it: a remitops table
it can list (information_schema shows only what a role holds a privilege on) or read is a finding.
Reads select no row (LIMIT 0): Postgres checks the privilege all the same, and no data is read.

On Supabase the schemas the Data API serves are a setting on its authenticator role
(pgrst.db_schemas); remitops among them is a finding.

What cannot be checked is named as skipped, never passed: an API role missing from the database,
a role the connecting user cannot become, and the exposed schemas outside Supabase or when they
are not set on that role. Types are not checked: PUBLIC may use every type, which reads no data.

Everything runs in one read-only transaction that is always rolled back, so the check cannot
change the database it checks. The command, for the hosted project:

    python -m remitops.core.data_api_boundary

connects with REMITOPS_BOOTSTRAP_ADMIN_URL (the administrator, who may become the API roles),
prints the report and exits 1 on any finding.
"""

import sys
from dataclasses import dataclass

import psycopg
from psycopg import errors, pq, sql
from psycopg.rows import TupleRow
from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from remitops.core.db_bootstrap import CONNECT_TIMEOUT_SECONDS, SCHEMA

API_ROLES = ("anon", "authenticated", "service_role")
PUBLIC = "public"
# Supabase's role for the Data API, and the setting that lists the schemas it serves.
AUTHENTICATOR = "authenticator"
EXPOSED_SETTING = "pgrst.db_schemas"
EXPOSED = "exposed schemas"

KINDS = {
    "r": "table",
    "p": "table",
    "v": "view",
    "m": "materialized view",
    "f": "foreign table",
    "S": "sequence",
}
TABLE_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
COLUMN_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "REFERENCES")
SEQUENCE_PRIVILEGES = ("USAGE", "SELECT", "UPDATE")
DEFAULT_KINDS = {"r": "tables", "S": "sequences", "f": "functions"}

type Connection = psycopg.Connection[TupleRow]


@dataclass(frozen=True)
class Finding:
    """Something in remitops a role can reach."""

    role: str
    object: str
    privilege: str


@dataclass(frozen=True)
class Skipped:
    """A check that could not run, and why."""

    check: str
    reason: str


@dataclass(frozen=True)
class Report:
    findings: tuple[Finding, ...]
    skipped: tuple[Skipped, ...]
    # The API roles tried as themselves.
    tried_as: tuple[str, ...]


@dataclass(frozen=True)
class _Relation:
    oid: int
    name: str
    kind: str

    @property
    def label(self) -> str:
        return f"{KINDS[self.kind]} {SCHEMA}.{self.name}"


_RELATIONS = """
SELECT c.oid, c.relname, c.relkind
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = %(schema)s AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
ORDER BY c.relname
"""

_FUNCTIONS = """
SELECT p.oid, p.proname || '(' || pg_get_function_identity_arguments(p.oid) || ')'
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = %(schema)s
ORDER BY 2
"""

# Default privileges in the schema, whoever set them, and everywhere for the schema's owner.
# Grantee 0 is PUBLIC.
_DEFAULTS = """
SELECT d.defaclobjtype, n.nspname, coalesce(r.rolname, 'public'), a.privilege_type
FROM pg_default_acl d
LEFT JOIN pg_namespace n ON n.oid = d.defaclnamespace
CROSS JOIN LATERAL aclexplode(d.defaclacl) a
LEFT JOIN pg_roles r ON r.oid = a.grantee
WHERE n.nspname = %(schema)s
   OR (d.defaclnamespace = 0
       AND d.defaclrole = (SELECT nspowner FROM pg_namespace WHERE nspname = %(schema)s))
"""

# Whether the schema's owner has a global default for functions at all: without one, Postgres
# lets PUBLIC execute every function the owner creates.
_OWNER_FUNCTION_DEFAULT = """
SELECT EXISTS (
    SELECT 1 FROM pg_default_acl
    WHERE defaclnamespace = 0 AND defaclobjtype = 'f'
      AND defaclrole = (SELECT nspowner FROM pg_namespace WHERE nspname = %(schema)s)
)
"""

_LISTED = """
SELECT table_name FROM information_schema.tables WHERE table_schema = %(schema)s
ORDER BY table_name
"""


def check(connection: Connection) -> Report:
    """The boundary as the catalog and the API roles see it. The connection must be idle: the
    check runs in a read-only transaction of its own, always rolled back."""
    if connection.info.transaction_status != pq.TransactionStatus.IDLE:
        raise ValueError("the boundary check needs an idle connection")
    findings: list[Finding] = []
    skipped: list[Skipped] = []
    tried_as: list[str] = []
    with connection.transaction(force_rollback=True):
        connection.execute("SET TRANSACTION READ ONLY")
        present = [role for role in API_ROLES if _role_exists(connection, role)]
        skipped.extend(
            Skipped(f"role {role}", "not in this database: it is not a Supabase database")
            for role in API_ROLES
            if role not in present
        )
        roles = (*present, PUBLIC)
        relations = [
            _Relation(int(row[0]), str(row[1]), str(row[2]))
            for row in connection.execute(_RELATIONS, {"schema": SCHEMA})
        ]
        findings.extend(_schema(connection, roles))
        findings.extend(_relations(connection, roles, relations))
        findings.extend(_functions(connection, roles))
        findings.extend(_defaults(connection, roles))
        for role in present:
            if _can_become(connection, role):
                findings.extend(_as_role(connection, role, relations))
                tried_as.append(role)
            else:
                skipped.append(Skipped(f"as {role}", "the connecting user cannot become this role"))
        exposed = _exposed(connection)
        if isinstance(exposed, Skipped):
            skipped.append(exposed)
        else:
            findings.extend(exposed)
    return Report(findings=tuple(findings), skipped=tuple(skipped), tried_as=tuple(tried_as))


def exit_code(report: Report) -> int:
    """1 with any finding; a skipped check alone is not a failure, and is printed."""
    return 1 if report.findings else 0


def render(report: Report) -> str:
    checked = ", ".join((*API_ROLES, "PUBLIC"))
    lines = [f"Data API boundary: schema {SCHEMA}, roles {checked}"]
    lines.append(f"Tried as: {', '.join(report.tried_as) or 'none'}")
    if report.findings:
        lines.append(f"Findings ({len(report.findings)}):")
        lines.extend(
            f"  {finding.role}: {finding.object}: {finding.privilege}"
            for finding in report.findings
        )
    else:
        lines.append("No finding: no API role reaches anything in the schema.")
    if report.skipped:
        lines.append(f"Skipped ({len(report.skipped)}), not passed:")
        lines.extend(f"  {item.check}: {item.reason}" for item in report.skipped)
    return "\n".join(lines)


def _role_exists(connection: Connection, role: str) -> bool:
    row = connection.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
    return row is not None


def _can_become(connection: Connection, role: str) -> bool:
    row = connection.execute("SELECT pg_has_role(current_user, %s, 'MEMBER')", (role,)).fetchone()
    return bool(row and row[0])


def _granted(
    connection: Connection, function: str, role: str, target: int | str, what: str
) -> bool:
    """Postgres's has_*_privilege for a role; an object by OID, a schema by name. The types are
    spelled out, so Postgres never chooses between the function's forms."""
    kind = sql.SQL("oid" if isinstance(target, int) else "text")
    query = sql.SQL("SELECT {}(%s::name, %s::{}, %s::text)").format(sql.Identifier(function), kind)
    row = connection.execute(query, (role, target, what)).fetchone()
    return bool(row and row[0])


def _schema(connection: Connection, roles: tuple[str, ...]) -> list[Finding]:
    return [
        Finding(role, f"schema {SCHEMA}", privilege)
        for role in roles
        for privilege in ("USAGE", "CREATE")
        if _granted(connection, "has_schema_privilege", role, SCHEMA, privilege)
    ]


def _relations(
    connection: Connection, roles: tuple[str, ...], relations: list[_Relation]
) -> list[Finding]:
    found: list[Finding] = []
    for relation in relations:
        for role in roles:
            if relation.kind == "S":
                found.extend(
                    Finding(role, relation.label, privilege)
                    for privilege in SEQUENCE_PRIVILEGES
                    if _granted(connection, "has_sequence_privilege", role, relation.oid, privilege)
                )
                continue
            held = [
                privilege
                for privilege in TABLE_PRIVILEGES
                if _granted(connection, "has_table_privilege", role, relation.oid, privilege)
            ]
            found.extend(Finding(role, relation.label, privilege) for privilege in held)
            # A privilege on some columns only: the table-wide one already covers them all.
            found.extend(
                Finding(role, relation.label, f"{privilege} on a column")
                for privilege in COLUMN_PRIVILEGES
                if privilege not in held
                and _granted(connection, "has_any_column_privilege", role, relation.oid, privilege)
            )
    return found


def _functions(connection: Connection, roles: tuple[str, ...]) -> list[Finding]:
    rows = connection.execute(_FUNCTIONS, {"schema": SCHEMA}).fetchall()
    return [
        Finding(role, f"function {SCHEMA}.{row[1]}", "EXECUTE")
        for row in rows
        for role in roles
        if _granted(connection, "has_function_privilege", role, int(row[0]), "EXECUTE")
    ]


def _defaults(connection: Connection, roles: tuple[str, ...]) -> list[Finding]:
    found: list[Finding] = []
    for kind, schema, grantee, privilege in connection.execute(_DEFAULTS, {"schema": SCHEMA}):
        if grantee not in roles or kind not in DEFAULT_KINDS:
            continue
        where = f" in {schema}" if schema is not None else ""
        target = f"default privileges on {DEFAULT_KINDS[kind]}{where}"
        found.append(Finding(grantee, target, privilege))
    row = connection.execute(_OWNER_FUNCTION_DEFAULT, {"schema": SCHEMA}).fetchone()
    if not (row and row[0]):
        found.append(Finding(PUBLIC, "default privileges on functions", "EXECUTE"))
    return found


def _as_role(connection: Connection, role: str, relations: list[_Relation]) -> list[Finding]:
    found: list[Finding] = []
    labels = {relation.name: relation.label for relation in relations}
    connection.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))
    try:
        for row in connection.execute(_LISTED, {"schema": SCHEMA}):
            name = str(row[0])
            found.append(Finding(role, labels.get(name, f"table {SCHEMA}.{name}"), "listed"))
        for relation in relations:
            if relation.kind == "S":
                continue
            query = sql.SQL("SELECT 1 FROM {} LIMIT 0").format(
                sql.Identifier(SCHEMA, relation.name)
            )
            if _allowed(connection, query):
                found.append(Finding(role, relation.label, "read"))
    finally:
        connection.execute("RESET ROLE")
    return found


def _allowed(connection: Connection, query: sql.Composed) -> bool:
    """Whether the current role may run the query, in a savepoint: a refusal ends only it.
    Privileges are checked before a statement runs, so any other error means it was allowed."""
    try:
        with connection.transaction():
            connection.execute(query)
    except errors.InsufficientPrivilege:
        return False
    except psycopg.Error:
        return True
    return True


def _exposed(connection: Connection) -> list[Finding] | Skipped:
    row = connection.execute(
        "SELECT rolconfig FROM pg_roles WHERE rolname = %s", (AUTHENTICATOR,)
    ).fetchone()
    if row is None:
        return Skipped(EXPOSED, f"no {AUTHENTICATOR} role: it is not a Supabase database")
    prefix = f"{EXPOSED_SETTING}="
    values = [entry[len(prefix) :] for entry in row[0] or [] if entry.startswith(prefix)]
    if not values:
        return Skipped(
            EXPOSED,
            f"{EXPOSED_SETTING} is not set on {AUTHENTICATOR}: check the project's API settings",
        )
    schemas = {part.strip().strip('"') for part in values[0].split(",")}
    return [Finding(AUTHENTICATOR, EXPOSED, SCHEMA)] if SCHEMA in schemas else []


class BoundarySettings(BaseSettings):
    """The administrator's URL only: the check needs no role password."""

    model_config = SettingsConfigDict(
        env_prefix="REMITOPS_BOOTSTRAP_",
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,
    )

    admin_url: SecretStr

    @field_validator("admin_url")
    @classmethod
    def _psycopg_driver(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().startswith("postgresql+psycopg://"):
            raise ValueError("the admin URL must start with postgresql+psycopg://")
        return value

    def conninfo(self) -> str:
        """The URL in the form libpq expects (without SQLAlchemy's driver suffix)."""
        url = self.admin_url.get_secret_value()
        return url.replace("postgresql+psycopg://", "postgresql://", 1)


def main() -> None:
    settings = BoundarySettings()
    with psycopg.connect(
        settings.conninfo(), autocommit=True, connect_timeout=CONNECT_TIMEOUT_SECONDS
    ) as connection:
        report = check(connection)
    sys.stdout.write(render(report) + "\n")
    sys.exit(exit_code(report))


if __name__ == "__main__":
    main()
