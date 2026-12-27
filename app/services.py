"""Use-cases behind the MCP tools. Transport-agnostic: every method takes the verified
``Principal`` and returns a ``ToolOutput`` (LLM-facing text + machine-readable dict).

Authorization lives here, not in the transport: scope checks per capability and tenant
scoping on every data access. The tenant is always ``principal.tenant`` - tools have no
tenant argument, so a prompt-injected model cannot ask for another tenant's data.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.domain import DOC_ID_RE, Document, InvalidInput, NotFound, PermissionDenied, Principal
from app.ports import KnowledgeIndex, SqlBackend
from app.security.injection import UNTRUSTED_NOTICE, wrap_untrusted
from app.sql.guard import SqlGuard

SCOPE_KB = "kb:read"
SCOPE_SQL = "sql:read"
SCOPE_KB_WRITE = "kb:write"  # HTTP document routes only; no tool can change documents
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


@dataclass(frozen=True)
class ToolOutput:
    text: str
    data: dict[str, Any]


def require_scope(principal: Principal, scope: str) -> None:
    if not principal.has_scope(scope):
        raise PermissionDenied(f"this token lacks the '{scope}' scope")


def clean_text(value: str, *, field: str, max_chars: int, min_chars: int = 1) -> str:
    value = _CONTROL_CHARS.sub(" ", value).strip()
    if len(value) < min_chars:
        raise InvalidInput(f"{field} must be at least {min_chars} characters")
    if len(value) > max_chars:
        raise InvalidInput(f"{field} must be at most {max_chars} characters")
    return value


class KnowledgeService:
    def __init__(
        self,
        index: KnowledgeIndex,
        sql: SqlBackend,
        guard: SqlGuard,
        *,
        max_query_chars: int = 500,
        default_k: int = 5,
        max_k: int = 20,
        document_max_chars: int = 40_000,
        sql_max_rows: int = 200,
        sql_timeout_ms: int = 2000,
    ) -> None:
        self._index = index
        self._sql = sql
        self._guard = guard
        self._max_query_chars = max_query_chars
        self._default_k = default_k
        self._max_k = max_k
        self._document_max_chars = document_max_chars
        self._sql_max_rows = sql_max_rows
        self._sql_timeout_ms = sql_timeout_ms

    # --- knowledge base --------------------------------------------------------------------

    async def search_docs(self, principal: Principal, query: str, top_k: int | None = None) -> ToolOutput:
        require_scope(principal, SCOPE_KB)
        query = clean_text(query, field="query", max_chars=self._max_query_chars, min_chars=2)
        k = top_k or self._default_k
        if not 1 <= k <= self._max_k:
            raise InvalidInput(f"top_k must be between 1 and {self._max_k}")

        hits = await self._index.search(principal.tenant, query, k)
        results: list[dict[str, Any]] = []
        blocks: list[str] = []
        for i, hit in enumerate(hits, start=1):
            c = hit.chunk
            block, suspected = wrap_untrusted(
                c.text,
                index=i,
                doc_id=c.doc_id,
                title=c.title,
                section=c.section,
                uri=c.uri,
                score=hit.score,
            )
            blocks.append(block)
            results.append(
                {
                    "index": i,
                    "doc_id": c.doc_id,
                    "title": c.title,
                    "section": c.section,
                    "uri": c.uri,
                    "score": hit.score,
                    "keyword_rank": hit.keyword_rank,
                    "vector_rank": hit.vector_rank,
                    "injection_suspected": suspected,
                    "text": c.text,
                }
            )

        if not hits:
            text = f"No documents matched the query {query!r}."
        else:
            text = (
                f"{UNTRUSTED_NOTICE}\nCite sources as [doc_id]. {len(hits)} result(s) for {query!r}:\n\n"
                + "\n\n".join(blocks)
            )
        return ToolOutput(text=text, data={"query": query, "results": results})

    async def get_document(self, principal: Principal, doc_id: str, offset: int = 0) -> ToolOutput:
        require_scope(principal, SCOPE_KB)
        doc = self.read_document(principal, doc_id)
        if offset < 0 or (offset and offset >= len(doc.text)):
            raise InvalidInput(f"offset must be between 0 and {len(doc.text) - 1}")
        end = offset + self._document_max_chars
        text = doc.text[offset:end]
        next_offset = end if end < len(doc.text) else None
        block, suspected = wrap_untrusted(text, doc_id=doc.doc_id, title=doc.title, uri=doc.uri)
        more = ""
        if next_offset is not None:
            more = (
                f"\n\nCharacters {offset}-{end} of {len(doc.text)}. "
                f"Call get_document again with offset={next_offset} for the next part."
            )
        return ToolOutput(
            text=f"{UNTRUSTED_NOTICE}\n\n{block}{more}",
            data={
                "doc_id": doc.doc_id,
                "title": doc.title,
                "uri": doc.uri,
                "text": text,
                "next_offset": next_offset,
                "injection_suspected": suspected,
            },
        )

    def read_document(self, principal: Principal, doc_id: str) -> Document:
        require_scope(principal, SCOPE_KB)
        doc_id = doc_id.strip().lower()
        if not DOC_ID_RE.match(doc_id):
            raise InvalidInput("doc_id must match [a-z0-9][a-z0-9_-]*")
        doc = self._index.get(principal.tenant, doc_id)
        if doc is None:
            # Same message whether the id exists in another tenant or nowhere: no oracle.
            raise NotFound(f"document '{doc_id}' not found")
        return doc

    def list_documents(self, principal: Principal) -> list[dict[str, str]]:
        require_scope(principal, SCOPE_KB)
        return [
            {"doc_id": d.doc_id, "title": d.title, "uri": d.uri}
            for d in self._index.list_documents(principal.tenant)
        ]

    # --- analytics database ----------------------------------------------------------------

    async def run_sql(self, principal: Principal, sql: str, max_rows: int | None = None) -> ToolOutput:
        require_scope(principal, SCOPE_SQL)
        limit = min(max_rows or self._sql_max_rows, self._sql_max_rows)
        if limit < 1:
            raise InvalidInput("max_rows must be positive")
        guarded = self._guard.check(sql)
        result = await self._sql.execute(principal.tenant, guarded.sql, limit, self._sql_timeout_ms)
        rows = [list(r) for r in result.rows]
        header = " | ".join(result.columns)
        lines = [" | ".join("" if v is None else str(v) for v in r) for r in rows]
        table_text = "\n".join([header, *lines]) if result.columns else "(no columns)"
        block, _ = wrap_untrusted(
            table_text, source="analytics_db", rows=len(rows), truncated=str(result.truncated).lower()
        )
        note = f" Result truncated to {limit} rows." if result.truncated else ""
        summary = f"Query returned {len(rows)} row(s) in {result.elapsed_ms} ms.{note}"
        return ToolOutput(
            text=f"{summary}\n{UNTRUSTED_NOTICE}\n{block}",
            data={
                "sql": guarded.sql,
                "columns": result.columns,
                "rows": rows,
                "row_count": len(rows),
                "truncated": result.truncated,
                "elapsed_ms": result.elapsed_ms,
            },
        )

    async def describe_schema(self, principal: Principal) -> ToolOutput:
        require_scope(principal, SCOPE_SQL)
        tables = self._sql.describe(principal.tenant, self._guard.allowed_tables)
        data = {
            "dialect": "sqlite",
            "tables": [
                {
                    "name": t.name,
                    "description": t.description,
                    "row_count": t.row_count,
                    "columns": [
                        {"name": c.name, "type": c.type, "nullable": c.nullable, "primary_key": c.primary_key}
                        for c in t.columns
                    ],
                }
                for t in tables
            ],
        }
        lines = ["SQLite analytics database (read-only, SELECT only). Queryable tables:"]
        for t in tables:
            cols = ", ".join(f"{c.name} {c.type}{' PK' if c.primary_key else ''}" for c in t.columns)
            lines.append(f"- {t.name} ({t.row_count} rows): {cols}. {t.description}")
        return ToolOutput(text="\n".join(lines), data=data)
