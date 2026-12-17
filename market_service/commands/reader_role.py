"""Reader-role bootstrap — the folded `db-reader-init` one-shot.

Executes ``db/reader_role.sql`` — the single source of truth for the
interpretation probe's Postgres grants — through psycopg2 as the database
owner, substituting the two psql variables the file declares (``pw``, the
reader password, and ``db``, the database name). The SQL file keeps its
psql-variable form so the manual invocation documented in its header still
works unchanged.

Idempotent by construction: the SQL creates the role if missing, resets its
password and attributes, REVOKEs everything, grants exactly the declared
surface, then asserts the closed tables are unreadable — a violation raises,
the one-shot exits non-zero, and nothing downstream starts on a wrong
boundary.

Runs AFTER ``alembic upgrade head`` in the same one-shot container; the
grants reference tables the migrations create.
"""

from __future__ import annotations

import logging
import os
import sys

import psycopg2

log = logging.getLogger("reader_role")

READER_ROLE_SQL_ENV = "READER_ROLE_SQL"
DEFAULT_SQL_PATH = "db/reader_role.sql"


def _literal(value: str) -> str:
    """Substitute a psql ``:'var'`` string literal."""
    return "'" + value.replace("'", "''") + "'"


def _identifier(value: str) -> str:
    """Substitute a psql ``:\"var\"`` SQL identifier."""
    return '"' + value.replace('"', '""') + '"'


def render(sql: str, password: str, database: str) -> str:
    return sql.replace(":'pw'", _literal(password)).replace(
        ':"db"', _identifier(database)
    )


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    dsn = (os.environ.get("DATABASE_URL") or "").strip()
    password = os.environ.get("PG_READER_PASSWORD") or ""
    database = os.environ.get("POSTGRES_DB") or "marketflow"
    path = os.environ.get(READER_ROLE_SQL_ENV, DEFAULT_SQL_PATH)

    missing = [
        name
        for name, value in (
            ("DATABASE_URL", dsn),
            ("PG_READER_PASSWORD", password),
        )
        if not value
    ]
    if missing:
        log.error("%s is not set — the reader role cannot converge", ", ".join(missing))
        return 1

    try:
        with open(path, encoding="utf-8") as handle:
            sql = handle.read()
    except OSError as err:
        log.error("cannot read %s: %s", path, err)
        return 1

    try:
        with psycopg2.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(render(sql, password, database))
    except psycopg2.Error as err:
        log.error("reader-role convergence FAILED (boundary wrong?): %s", err)
        return 1

    log.info(
        "reader role converged: interpret_ro granted the declared surface, "
        "closed tables verified unreadable (db=%s)", database,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
