# ADR 0002: Defence-in-depth for LLM-generated SQL

**Status:** Accepted

## Context
`run_sql` executes SQL written by a model that may be confused or prompt-injected. It must
never write, never read other tenants' data or sensitive tables, and never exhaust resources.

## Options
1. Regex / keyword blocklist (`DROP`, `DELETE`, `;`...).
2. Parse with a real SQL parser and allowlist the AST shape.
3. Rely on database permissions only (read-only user / read-only file).
4. No free-form SQL: expose parameterised "metric" tools only.

## Decision
2 + 3 together, plus resource limits: sqlglot AST allowlist -> SQLite opened `mode=ro` with
`query_only` -> SQLite authorizer callback (table + function allowlist) -> progress-handler
timeout and row cap. Physical per-tenant database files. The executed statement is the one
re-rendered from the validated AST.

## Consequences
* (+) Regexes lose to comments, casing, CTE writes (`WITH d AS (DELETE ... RETURNING *)`) and
  dialect quirks; an AST check sees the real structure. 40+ bypass cases are in the test suite.
* (+) Any one layer failing is not a breach: tests run unguarded SQL directly against the
  backend and it is still refused.
* (+) Executing re-rendered SQL closes parser-differential tricks.
* (-) Some legitimate SQL is rejected (table-valued functions like `json_each`, schema-qualified
  names). Acceptable for analytics; the error message tells the model why.
* (-) Option 4 is safer still for high-stakes data; free-form SQL is a product decision. The
  table allowlist (`MCPKS_SQL_ALLOWED_TABLES`) is the knob in between.
