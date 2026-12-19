"""Composition root: the only module that chooses concrete adapters (dependency injection)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

import structlog

from app.config import Settings
from app.domain import Principal
from app.knowledge.embeddings import HashingEmbedder, VoyageEmbedder
from app.knowledge.loader import load_corpus
from app.knowledge.search import MemoryKnowledgeIndex
from app.ports import AuditSink, Embedder, RateLimiter
from app.security.audit import JsonLinesAuditSink
from app.security.auth import JwtTokenVerifier
from app.security.ratelimit import TokenBucketLimiter
from app.services import KnowledgeService
from app.sql.guard import SqlGuard
from app.sql.seed import ensure_databases
from app.sql.sqlite import SqliteBackend

Transport = Literal["stdio", "http", "inproc"]
log = structlog.get_logger("container")


@dataclass
class Container:
    settings: Settings
    transport: Transport
    index: MemoryKnowledgeIndex
    service: KnowledgeService
    limiter: RateLimiter
    audit: AuditSink
    token_verifier: JwtTokenVerifier | None
    local_principal: Principal | None
    ready: bool = field(default=False)

    async def start(self) -> None:
        s = self.settings
        created = ensure_databases(s.sql_dir, s.tenant_list())
        if created:
            log.info("seeded_sample_databases", count=len(created))
        docs = load_corpus(s.kb_dir, s.tenant_list())
        chunks = await self.index.add_documents(docs)
        log.info("knowledge_index_loaded", documents=len(docs), chunks=chunks, tenants=s.tenant_list())
        self.ready = True


def build_container(
    settings: Settings,
    transport: Transport,
    *,
    audit: AuditSink | None = None,
    limiter: RateLimiter | None = None,
) -> Container:
    embedder: Embedder
    if settings.embedding_provider == "voyage":
        if settings.voyage_api_key is None:
            raise ValueError("MCPKS_VOYAGE_API_KEY is required for the voyage embedding provider")
        embedder = VoyageEmbedder(
            settings.voyage_api_key.get_secret_value(), settings.voyage_model, settings.embedding_dim
        )
    else:
        embedder = HashingEmbedder(settings.embedding_dim)

    index = MemoryKnowledgeIndex(embedder, rrf_k=settings.rrf_k)
    guard = SqlGuard(settings.allowed_tables(), max_chars=settings.sql_max_query_chars)
    service = KnowledgeService(
        index,
        SqliteBackend(settings.sql_dir, settings.allowed_tables()),
        guard,
        max_query_chars=settings.max_query_chars,
        default_k=settings.search_default_k,
        max_k=settings.search_max_k,
        sql_max_rows=settings.sql_max_rows,
        sql_timeout_ms=settings.sql_timeout_ms,
    )

    http_auth = transport == "http" and settings.auth_mode != "none"
    verifier = JwtTokenVerifier(settings) if http_auth else None
    # A local identity exists only where there is no bearer token to derive one from:
    # stdio (one local user), in-process tests, or HTTP with auth explicitly disabled in dev.
    local: Principal | None = None
    if not http_auth:
        local = Principal(
            tenant=settings.stdio_tenant,
            client_id=f"local-{transport}",
            subject=None,
            scopes=frozenset(settings.stdio_scopes.split()),
            transport=transport,
        )

    return Container(
        settings=settings,
        transport=transport,
        index=index,
        service=service,
        limiter=limiter or TokenBucketLimiter(settings.rate_limit_per_minute, settings.rate_limit_burst),
        audit=audit or JsonLinesAuditSink(settings.audit_log_path),
        token_verifier=verifier,
        local_principal=local,
    )
