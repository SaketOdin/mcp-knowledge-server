"""Database-level defences hold even if the SQL guard were bypassed entirely."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.domain import NotFound, QueryTimeout, SqlRejected
from app.sql.seed import ensure_databases
from app.sql.sqlite import SqliteBackend

ALLOWED = frozenset({"customers", "orders", "products", "support_tickets"})


@pytest.fixture
def backend(tmp_path: Path) -> SqliteBackend:
    ensure_databases(tmp_path, ["acme", "globex"])
    return SqliteBackend(tmp_path, ALLOWED)


async def test_reads_allowlisted_table(backend: SqliteBackend) -> None:
    result = await backend.execute("acme", "SELECT COUNT(*) FROM customers", 10, 2000)
    assert result.rows == [(120,)]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM employees_pii",  # authorizer: table not allowlisted
        "SELECT name FROM sqlite_master",
        "DELETE FROM orders",  # authorizer + read-only connection
        "UPDATE customers SET plan = 'x'",
        "CREATE TABLE x (id INTEGER)",
        "PRAGMA query_only = OFF",
        "ATTACH DATABASE ':memory:' AS m",
        "SELECT randomblob(10)",  # authorizer: blocked function
    ],
)
async def test_authorizer_and_read_only_connection_block_unguarded_sql(
    backend: SqliteBackend, sql: str
) -> None:
    with pytest.raises(SqlRejected):
        await backend.execute("acme", sql, 10, 2000)


async def test_runaway_query_is_cancelled(backend: SqliteBackend) -> None:
    sql = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT COUNT(*) FROM c"
    with pytest.raises(QueryTimeout):
        await backend.execute("acme", sql, 10, 100)


async def test_row_cap_truncates(backend: SqliteBackend) -> None:
    result = await backend.execute("acme", "SELECT id FROM orders", 25, 2000)
    assert len(result.rows) == 25 and result.truncated


async def test_tenants_are_physically_separate(backend: SqliteBackend) -> None:
    acme = await backend.execute("acme", "SELECT COUNT(*) FROM customers", 1, 2000)
    globex = await backend.execute("globex", "SELECT COUNT(*) FROM customers", 1, 2000)
    assert acme.rows != globex.rows


@pytest.mark.parametrize("tenant", ["../acme", "ACME", "unknown", "acme/../globex"])
async def test_rejects_bad_tenant_ids(backend: SqliteBackend, tenant: str) -> None:
    with pytest.raises(NotFound):
        await backend.execute(tenant, "SELECT 1", 1, 2000)


def test_describe_hides_non_allowlisted_tables(backend: SqliteBackend) -> None:
    tables = backend.describe("acme", ALLOWED)
    assert {t.name for t in tables} == ALLOWED
    assert all(t.row_count > 0 for t in tables)
