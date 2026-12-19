"""SQL guard: allowed shapes pass, every bypass attempt is rejected before execution."""

from __future__ import annotations

import pytest

from app.domain import SqlRejected
from app.sql.guard import SqlGuard

ALLOWED = frozenset({"customers", "orders", "products", "support_tickets"})


@pytest.fixture
def guard() -> SqlGuard:
    return SqlGuard(ALLOWED, max_chars=4000)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM customers",
        "select region, count(*) from customers group by region order by 2 desc limit 5",
        "SELECT c.region, SUM(o.amount_usd) FROM orders o JOIN customers c ON c.id = o.customer_id "
        "GROUP BY 1",
        "WITH paid AS (SELECT * FROM orders WHERE status = 'paid') SELECT COUNT(*) FROM paid",
        "SELECT id FROM customers UNION SELECT customer_id FROM orders",
        "SELECT * FROM (SELECT * FROM orders WHERE amount_usd > 100) AS big",
        "SELECT * FROM main.customers",
        "SELECT name FROM customers WHERE name LIKE '%drop table%'",  # keyword inside a literal is data
        "SELECT 1 + 1",
        "SELECT * FROM customers -- trailing comment",
    ],
)
def test_allows_read_only_selects(guard: SqlGuard, sql: str) -> None:
    guarded = guard.check(sql)
    assert guarded.sql.upper().startswith(("SELECT", "WITH"))


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        # stacked statements
        ("SELECT 1; DROP TABLE customers", "exactly one statement"),
        ("SELECT * FROM customers; DELETE FROM orders", "exactly one statement"),
        ("SELECT 1;;SELECT 2", "exactly one statement"),
        # writes / DDL as the root statement
        ("DROP TABLE customers", "only SELECT"),
        ("DELETE FROM orders", "only SELECT"),
        ("dElEtE fRoM orders", "only SELECT"),
        ("UPDATE customers SET plan = 'enterprise'", "only SELECT"),
        ("INSERT INTO orders VALUES (1, 1, 1, 1.0, 'paid', '2026-01-01')", "only SELECT"),
        ("REPLACE INTO orders VALUES (1, 1, 1, 1.0, 'paid', '2026-01-01')", "only SELECT"),
        ("CREATE TABLE x (id INT)", "only SELECT"),
        ("CREATE TEMP VIEW v AS SELECT * FROM customers", "only SELECT"),
        ("ALTER TABLE customers ADD COLUMN x INT", "only SELECT"),
        ("VACUUM INTO '/tmp/stolen.db'", "only SELECT"),
        # writes hidden inside a CTE
        ("WITH d AS (DELETE FROM orders RETURNING *) SELECT * FROM d", "not allowed"),
        ("WITH u AS (UPDATE customers SET plan='x' RETURNING id) SELECT * FROM u", "not allowed"),
        # PRAGMA / ATTACH / transactions
        ("PRAGMA table_info(customers)", "only SELECT"),
        ("PRAGMA query_only = OFF", "only SELECT"),
        ("ATTACH DATABASE '/etc/passwd' AS pw", "only SELECT"),
        ("DETACH DATABASE pw", "only SELECT"),
        ("BEGIN; DELETE FROM orders; COMMIT", "exactly one statement"),
        ("SELECT * INTO backup FROM customers", "not allowed"),
        # comments used to hide or split keywords
        ("SELECT 1 /* harmless */; DROP TABLE customers -- bye", "exactly one statement"),
        ("DR/**/OP TABLE customers", "could not parse"),
        # schema / catalog snooping and non-allowlisted tables
        ("SELECT * FROM sqlite_master", "allowlist"),
        ("SELECT * FROM sqlite_schema", "allowlist"),
        ("SELECT * FROM employees_pii", "allowlist"),
        ("SELECT * FROM customers WHERE id IN (SELECT id FROM employees_pii)", "allowlist"),
        ("SELECT id FROM customers UNION SELECT salary_usd FROM employees_pii", "allowlist"),
        ("WITH x AS (SELECT * FROM employees_pii) SELECT * FROM x", "allowlist"),
        ("SELECT * FROM other.customers", "schema-qualified"),
        ("SELECT * FROM temp.customers", "schema-qualified"),
        # table-valued and dangerous functions
        ("SELECT * FROM pragma_table_info('customers')", "table-valued"),
        ("SELECT * FROM json_each('[1,2]')", "table-valued"),
        ("SELECT load_extension('/tmp/evil.so')", "function 'load_extension'"),
        ("SELECT readfile('/etc/passwd')", "function 'readfile'"),
        ("SELECT randomblob(1000000000)", "function 'randomblob'"),
        ("SELECT sqlite_version()", "function 'sqlite_version'"),
        # junk
        ("", "empty"),
        ("   ", "empty"),
        ("SELECT 1\x00; DROP TABLE x", "NUL"),
    ],
)
def test_rejects_bypass_attempts(guard: SqlGuard, sql: str, reason: str) -> None:
    with pytest.raises(SqlRejected) as exc:
        guard.check(sql)
    assert reason.lower() in str(exc.value).lower()


def test_rejects_overlong_query() -> None:
    guard = SqlGuard(ALLOWED, max_chars=50)
    with pytest.raises(SqlRejected, match="longer than"):
        guard.check("SELECT * FROM customers WHERE name = '" + "a" * 100 + "'")


def test_executes_canonical_sql_without_comments(guard: SqlGuard) -> None:
    guarded = guard.check("SELECT /* sneaky */ id FROM customers -- tail")
    assert "sneaky" not in guarded.sql and "tail" not in guarded.sql
    assert guarded.tables == frozenset({"customers"})


def test_cte_names_do_not_count_as_tables(guard: SqlGuard) -> None:
    guarded = guard.check("WITH t AS (SELECT * FROM orders) SELECT * FROM t")
    assert guarded.tables == frozenset({"orders"})
