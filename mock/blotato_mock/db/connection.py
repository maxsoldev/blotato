"""Postgres connection and schema reset for the simulation harness (06 §11).

Each test resets the `public` schema and loads `schema.sql`. Set `MOCK_DSN` to use another database.
"""

import os
from pathlib import Path
from typing import LiteralString, cast

import psycopg
from psycopg.rows import DictRow, dict_row

DSN = os.environ.get("MOCK_DSN", "postgresql://mock:mock@localhost:55432/mock")
SCHEMA = Path(__file__).resolve().parents[2] / "schema.sql"

type Conn = psycopg.Connection[DictRow]


def connect(dsn: str = DSN) -> Conn:
    """Autocommit connection; every unit of work opens `with conn.transaction()` itself."""
    return psycopg.Connection[DictRow].connect(dsn, autocommit=True, row_factory=dict_row)


def reset_schema(dsn: str = DSN) -> None:
    with connect(dsn) as conn:
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("CREATE SCHEMA public")
        # psycopg types queries as LiteralString against SQL injection; this is our own DDL file.
        conn.execute(cast("LiteralString", SCHEMA.read_text()))
