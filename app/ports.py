"""Ports (hexagonal architecture): the interfaces the core depends on.

Adapters live next to their concern (``app/knowledge``, ``app/sql``, ``app/security``);
``app/container.py`` is the only place that picks concrete implementations.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from app.domain import Document, SearchHit, SqlResult, TableInfo


class Embedder(Protocol):
    dim: int

    async def embed_documents(self, texts: list[str]) -> list[list[float]]: ...
    async def embed_query(self, text: str) -> list[float]: ...


class Reranker(Protocol):
    async def score(self, query: str, texts: list[str]) -> list[float]:
        """One relevance score per text; higher is better."""
        ...


class KnowledgeIndex(Protocol):
    """Tenant-partitioned document store + search index."""

    async def search(self, tenant: str, query: str, k: int) -> list[SearchHit]: ...
    def get(self, tenant: str, doc_id: str) -> Document | None: ...
    def list_documents(self, tenant: str) -> list[Document]: ...


class SqlBackend(Protocol):
    """Executes statements that have already passed the SQL guard, read-only."""

    async def execute(self, tenant: str, sql: str, max_rows: int, timeout_ms: int) -> SqlResult: ...
    def describe(self, tenant: str, tables: frozenset[str]) -> list[TableInfo]: ...


class RateLimiter(Protocol):
    def try_acquire(self, key: str) -> tuple[bool, float]:
        """Return (allowed, retry_after_seconds)."""
        ...


class AuditSink(Protocol):
    def emit(self, event: Mapping[str, Any]) -> None: ...
