"""Read-only SQLite adapter for the ``SqlBackend`` port.

Layers 2 and 3 of read-only enforcement (layer 1 is ``SqlGuard``):

2. The database file is opened with ``mode=ro`` and ``PRAGMA query_only=ON``.
3. A SQLite *authorizer* callback runs for every operation SQLite plans to perform and
   denies anything that is not a read of an allowlisted table or a safe function call.

Plus resource limits: a progress handler aborts statements that exceed the timeout (this
catches runaway recursive CTEs and cartesian joins) and ``fetchmany`` caps returned rows.

Tenancy is physical: each tenant has its own database file, so a query cannot reach another
tenant's rows no matter what SQL it contains.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import anyio

from app.domain import TENANT_RE, ColumnInfo, NotFound, QueryTimeout, SqlRejected, SqlResult, TableInfo
from app.sql.guard import BLOCKED_FUNCTIONS
from app.sql.seed import TABLE_DESCRIPTIONS

_SQLITE_RECURSIVE = getattr(sqlite3, "SQLITE_RECURSIVE", 33)
_ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, _SQLITE_RECURSIVE}


class SqliteBackend:
    def __init__(self, sql_dir: Path, allowed_tables: frozenset[str]) -> None:
        self._dir = sql_dir
        self._allowed = allowed_tables

    def _path(self, tenant: str) -> Path:
        if not TENANT_RE.match(tenant):
            raise NotFound("unknown tenant")
        path = self._dir / f"{tenant}.db"
        if not path.is_file():
            raise NotFound("no analytics database for this tenant")
        return path

    def _connect(self, tenant: str) -> sqlite3.Connection:
        uri = self._path(tenant).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        conn.execute("PRAGMA query_only = ON")
        return conn

    def _authorizer(
        self, action: int, arg1: str | None, arg2: str | None, db: str | None, _trigger: str | None
    ) -> int:
        if action not in _ALLOWED_ACTIONS:
            return sqlite3.SQLITE_DENY
        # For reads, db is None only for CTE references; real tables report their schema ("main").
        if (
            action == sqlite3.SQLITE_READ
            and db is not None
            and (db != "main" or (arg1 or "").lower() not in self._allowed)
        ):
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_FUNCTION:
            fname = (arg2 or "").lower()
            if fname in BLOCKED_FUNCTIONS or fname.startswith(("sqlite_", "pragma_")):
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def _execute_sync(self, tenant: str, sql: str, max_rows: int, timeout_ms: int) -> SqlResult:
        conn = self._connect(tenant)
        started = time.perf_counter()
        deadline = started + timeout_ms / 1000

        def progress() -> int:
            return 1 if time.perf_counter() > deadline else 0  # non-zero aborts the statement

        try:
            conn.set_authorizer(self._authorizer)
            conn.set_progress_handler(progress, 1000)
            cur = conn.execute(sql)
            rows = cur.fetchmany(max_rows + 1)
            columns = [d[0] for d in cur.description or []]
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "interrupted" in msg:
                raise QueryTimeout(f"query exceeded {timeout_ms} ms and was cancelled") from exc
            if "not authorized" in msg or "prohibited" in msg:
                raise SqlRejected("the database refused this operation (read-only)") from exc
            raise SqlRejected(f"query failed: {str(exc)[:200]}") from exc
        except sqlite3.DatabaseError as exc:
            raise SqlRejected(f"query failed: {str(exc)[:200]}") from exc
        finally:
            conn.close()
        elapsed = (time.perf_counter() - started) * 1000
        return SqlResult(
            columns=columns,
            rows=[tuple(r) for r in rows[:max_rows]],
            truncated=len(rows) > max_rows,
            elapsed_ms=round(elapsed, 2),
        )

    async def execute(self, tenant: str, sql: str, max_rows: int, timeout_ms: int) -> SqlResult:
        return await anyio.to_thread.run_sync(self._execute_sync, tenant, sql, max_rows, timeout_ms)

    def describe(self, tenant: str, tables: frozenset[str]) -> list[TableInfo]:
        # Trusted, server-built statements only (table names come from the allowlist).
        conn = self._connect(tenant)
        try:
            existing = {
                r[0].lower()
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            }
            out: list[TableInfo] = []
            for name in sorted(tables & existing):
                cols = [
                    ColumnInfo(name=r[1], type=r[2] or "", nullable=not r[3], primary_key=bool(r[5]))
                    for r in conn.execute(f'PRAGMA table_info("{name}")').fetchall()
                ]
                count = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]  # noqa: S608
                out.append(
                    TableInfo(
                        name=name,
                        columns=cols,
                        row_count=int(count),
                        description=TABLE_DESCRIPTIONS.get(name, ""),
                    )
                )
            return out
        finally:
            conn.close()
