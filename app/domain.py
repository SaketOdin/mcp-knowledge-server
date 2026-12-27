"""Domain model and errors. Pure Python: no MCP, HTTP or database imports."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

TENANT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
DOC_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,127}$")


# --- Errors -------------------------------------------------------------------------------
# Every error carries a message that is safe to show to the caller (no internals, no data
# from other tenants). The MCP layer turns them into `isError` tool results.


class DomainError(Exception):
    code = "error"


class InvalidInput(DomainError):
    code = "invalid_input"


class PermissionDenied(DomainError):
    code = "permission_denied"


class NotFound(DomainError):
    code = "not_found"


class SqlRejected(DomainError):
    """The SQL guard refused a statement before it reached the database."""

    code = "sql_rejected"


class QueryTimeout(DomainError):
    code = "timeout"


class RateLimited(DomainError):
    code = "rate_limited"


class Unavailable(DomainError):
    """A dependency failed; trying again later can work."""

    code = "unavailable"


# --- Identity -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Principal:
    """Who is calling. Built from a verified access token (HTTP) or local config (stdio)."""

    tenant: str
    client_id: str
    subject: str | None
    scopes: frozenset[str]
    transport: str  # "http" | "stdio" | "inproc"

    @property
    def rate_limit_key(self) -> str:
        return f"{self.tenant}:{self.client_id}"

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes


# --- Knowledge base -----------------------------------------------------------------------


@dataclass(frozen=True)
class Document:
    tenant: str
    doc_id: str
    title: str
    text: str
    path: str = ""
    warning: str | None = None  # e.g. scanned pages that contain no text

    @property
    def uri(self) -> str:
        return f"kb://docs/{self.doc_id}"


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    tenant: str
    doc_id: str
    title: str
    section: str
    text: str
    anchor: str

    @property
    def uri(self) -> str:
        return f"kb://docs/{self.doc_id}#{self.anchor}"


@dataclass(frozen=True)
class SearchHit:
    chunk: Chunk
    score: float
    keyword_rank: int | None
    vector_rank: int | None


# --- SQL ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class SqlResult:
    columns: list[str]
    rows: list[tuple[Any, ...]]
    truncated: bool
    elapsed_ms: float


@dataclass(frozen=True)
class ColumnInfo:
    name: str
    type: str
    nullable: bool
    primary_key: bool


@dataclass(frozen=True)
class TableInfo:
    name: str
    columns: list[ColumnInfo]
    row_count: int
    description: str = ""


@dataclass
class CallRecord:
    """Mutable per-call scratchpad the tool layer fills in for the audit log."""

    tool: str
    detail: dict[str, Any] = field(default_factory=dict)
    error_code: str | None = None
