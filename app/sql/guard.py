"""SQL guard: parse first, allowlist second, execute last.

The guard is the first of three independent read-only layers (see ``app/sql/sqlite.py`` for
the other two: a ``mode=ro`` connection with ``PRAGMA query_only`` and a SQLite authorizer
callback). Blocklisting keywords with regexes is easy to bypass (comments, casing, unicode,
CTEs that write); instead we parse into an AST with sqlglot and accept only a narrow shape:

* exactly one statement;
* the root is a ``SELECT`` or a set operation (``UNION``/``INTERSECT``/``EXCEPT``) of them;
* no write/DDL/transaction/PRAGMA/ATTACH node *anywhere* in the tree (catches CTE writes);
* every table is on the allowlist (or is a CTE defined in the same statement), unqualified
  or in ``main`` - so no ``sqlite_master``, no attached databases;
* no table-valued functions (``pragma_table_info(...)``, ``json_each(...)``) and no
  dangerous scalar functions (``load_extension``, ``readfile``, ``randomblob`` ...).

The statement that is executed is the one sqlglot re-renders from the validated AST, not
the caller's raw text, which closes parser-differential tricks (comments, odd quoting).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from app.domain import SqlRejected

# sqlglot logs a warning when it falls back to an opaque `Command`; we reject those anyway.
logging.getLogger("sqlglot").setLevel(logging.ERROR)

_ROOT_TYPES: tuple[type[exp.Expression], ...] = (exp.Select, exp.Union, exp.Intersect, exp.Except)

_FORBIDDEN_NAMES = (
    "Insert",
    "Update",
    "Delete",
    "Merge",
    "Create",
    "Drop",
    "Alter",
    "AlterTable",
    "Command",
    "Pragma",
    "Attach",
    "Detach",
    "Transaction",
    "Commit",
    "Rollback",
    "Set",
    "Use",
    "Copy",
    "LoadData",
    "Into",
    "Grant",
    "Revoke",
    "TruncateTable",
    "Analyze",
    "Kill",
)
_FORBIDDEN_TYPES: tuple[type[exp.Expression], ...] = tuple(
    t for t in (getattr(exp, n, None) for n in _FORBIDDEN_NAMES) if isinstance(t, type)
)

# File/extension access and memory-amplification helpers. Anything starting with
# ``sqlite_`` or ``pragma_`` is blocked too. The SQLite authorizer enforces the same list.
BLOCKED_FUNCTIONS = frozenset(
    {"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer", "randomblob", "zeroblob"}
)


@dataclass(frozen=True)
class GuardedQuery:
    sql: str  # canonical SQL rendered from the validated AST
    tables: frozenset[str]


class SqlGuard:
    def __init__(self, allowed_tables: frozenset[str], max_chars: int = 4000) -> None:
        self._allowed = frozenset(t.lower() for t in allowed_tables)
        self._max_chars = max_chars

    @property
    def allowed_tables(self) -> frozenset[str]:
        return self._allowed

    def check(self, sql: str) -> GuardedQuery:
        if not sql or not sql.strip():
            raise SqlRejected("empty query")
        if len(sql) > self._max_chars:
            raise SqlRejected(f"query longer than {self._max_chars} characters")
        if "\x00" in sql:
            raise SqlRejected("NUL bytes are not allowed")

        try:
            statements = [s for s in sqlglot.parse(sql, read="sqlite") if s is not None]
        except SqlglotError as exc:
            raise SqlRejected(f"could not parse SQL: {str(exc).splitlines()[0][:200]}") from exc

        if len(statements) != 1:
            raise SqlRejected("exactly one statement is allowed")
        root = statements[0]
        if not isinstance(root, _ROOT_TYPES):
            raise SqlRejected(f"only SELECT queries are allowed (got {root.key.upper()})")

        for node in root.walk():
            if isinstance(node, _FORBIDDEN_TYPES):
                raise SqlRejected(f"{node.key.upper()} is not allowed in a read-only query")

        cte_names = {cte.alias_or_name.lower() for cte in root.find_all(exp.CTE)}
        tables: set[str] = set()
        for table in root.find_all(exp.Table):
            name = table.name.lower()
            if not name:
                raise SqlRejected("table-valued functions are not allowed")
            if table.args.get("catalog") is not None or table.db.lower() not in ("", "main"):
                raise SqlRejected("schema-qualified tables outside 'main' are not allowed")
            if name in cte_names and not table.db:
                continue
            if name not in self._allowed:
                raise SqlRejected(f"table '{name}' is not on the allowlist")
            tables.add(name)

        for func in root.find_all(exp.Func):
            # Check the name as SQLite will see it (sqlglot maps some functions to generic
            # nodes, e.g. sqlite_version() -> CurrentVersion) as well as the parsed name.
            names = {func.sql(dialect="sqlite").split("(", 1)[0].strip().lower()}
            if isinstance(func, exp.Anonymous):
                names.add(func.name.lower())
            for fname in names:
                if fname in BLOCKED_FUNCTIONS or fname.startswith(("sqlite_", "pragma_")):
                    raise SqlRejected(f"function '{fname}' is not allowed")

        return GuardedQuery(sql=root.sql(dialect="sqlite", comments=False), tables=frozenset(tables))
