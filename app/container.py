"""Composition root: the only module that chooses concrete adapters (dependency injection)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

import anyio
import structlog

from app.config import Settings
from app.domain import Principal
from app.knowledge.embeddings import (
    CachedEmbedder,
    FastEmbedder,
    HashingEmbedder,
    LocalReranker,
    VoyageEmbedder,
)
from app.knowledge.library import DocumentLibrary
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
    library: DocumentLibrary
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
        documents = await self.library.refresh()
        log.info("knowledge_index_loaded", documents=documents, tenants=s.tenant_list())
        self.ready = True

    async def watch(self) -> None:
        """Pick up files that were added, changed or deleted while the server runs."""
        while self.settings.kb_refresh_seconds > 0:
            await anyio.sleep(self.settings.kb_refresh_seconds)
            try:
                changed = await self.library.refresh()
            except Exception as exc:  # e.g. the volume or the embedding API is away for a moment
                log.warning("knowledge_refresh_failed", error=type(exc).__name__, detail=str(exc)[:200])
                continue
            if changed:
                log.info("knowledge_index_refreshed", changed=changed)


def build_container(
    settings: Settings,
    transport: Transport,
    *,
    audit: AuditSink | None = None,
    limiter: RateLimiter | None = None,
) -> Container:
    embedder: Embedder
    model: str = settings.embedding_provider
    if settings.embedding_provider == "voyage":
        if settings.voyage_api_key is None:
            raise ValueError("MCPKS_VOYAGE_API_KEY is required for the voyage embedding provider")
        embedder = VoyageEmbedder(
            settings.voyage_api_key.get_secret_value(), settings.voyage_model, settings.embedding_dim
        )
        model += f"/{settings.voyage_model}"
    elif settings.embedding_provider == "fastembed":
        embedder = FastEmbedder(settings.embedding_model)
        model += f"/{settings.embedding_model}"
    else:
        embedder = HashingEmbedder(settings.embedding_dim)
    if settings.embedding_cache:
        embedder = CachedEmbedder(embedder, f"{model}/{embedder.dim}", settings.embedding_cache)

    index = MemoryKnowledgeIndex(
        embedder,
        rrf_k=settings.rrf_k,
        reranker=LocalReranker(settings.rerank_model) if settings.reranker == "local" else None,
        rerank_candidates=settings.rerank_candidates,
    )
    library = DocumentLibrary(
        settings.kb_dir, settings.tenant_list(), index, max_chunks=settings.max_chunks_per_document
    )
    guard = SqlGuard(settings.allowed_tables(), max_chars=settings.sql_max_query_chars)
    service = KnowledgeService(
        index,
        SqliteBackend(settings.sql_dir, settings.allowed_tables()),
        guard,
        max_query_chars=settings.max_query_chars,
        default_k=settings.search_default_k,
        max_k=settings.search_max_k,
        document_max_chars=settings.document_max_chars,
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
        library=library,
        service=service,
        limiter=limiter or TokenBucketLimiter(settings.rate_limit_per_minute, settings.rate_limit_burst),
        audit=audit or JsonLinesAuditSink(settings.audit_log_path),
        token_verifier=verifier,
        local_principal=local,
    )
