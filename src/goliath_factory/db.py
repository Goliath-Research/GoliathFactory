"""Shared database connection helpers for domain actions."""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Generator, Optional

import psycopg

# Passed as an explicit connection parameter so PGSSLMODE or a service file
# cannot weaken it. The server certificate is checked against PGSSLROOTCERT
# (libpq default: ~/.postgresql/root.crt) and must name PGHOST.
SSLMODE = "verify-full"


def libpq_configured() -> bool:
    return bool(os.environ.get("PGHOST") and os.environ.get("PGDATABASE") and os.environ.get("PGUSER"))


def open_connection(*, user: Optional[str] = None) -> psycopg.Connection:
    return psycopg.connect(
        host=os.environ["PGHOST"],
        port=os.environ.get("PGPORT", "5432"),
        dbname=os.environ["PGDATABASE"],
        user=user or os.environ["PGUSER"],
        password=os.environ.get("PGPASSWORD"),
        sslmode=SSLMODE,
    )


@contextmanager
def connect(
    *,
    user: Optional[str] = None,
) -> Generator[psycopg.Connection, None, None]:
    if not libpq_configured():
        raise RuntimeError("Set PGHOST, PGDATABASE, and PGUSER for database access")
    with open_connection(user=user) as conn:
        yield conn


def user_id_from_context(context: dict[str, object] | None) -> int | None:
    if not context:
        return None
    raw = context.get("user_id") or context.get("session_user_id")
    if raw is None:
        return None
    if not isinstance(raw, (int, str)):
        return None
    return int(raw)
