"""Typed configuration loaded from environment variables (12-factor), prefix ``MCPKS_``."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Clearly-labelled development secret. ``Settings`` refuses to start with it when env=prod.
DEV_HS256_SECRET = "dev-only-insecure-hs256-secret-do-not-use-in-prod-0000"  # noqa: S105

AuthMode = Literal["none", "hs256", "jwks"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="MCPKS_", extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"
    service_name: str = "mcp-knowledge-server"
    version: str = "0.2.0"

    # --- Data
    data_dir: Path = Path("data")
    # Tenants this deployment serves. A token whose tenant is not listed is rejected.
    tenants: str = "acme,globex"
    # How often to look for new, changed and deleted files. 0 = only at startup.
    kb_refresh_seconds: float = Field(default=30, ge=0)
    max_upload_mb: int = Field(default=25, ge=1)
    max_chunks_per_document: int = Field(default=2000, ge=1)
    # get_document returns at most this much at a time, so one book can't fill the model's context.
    document_max_chars: int = Field(default=40_000, ge=1000)

    # --- HTTP transport
    host: str = "127.0.0.1"
    port: int = 8000
    # Public URL of the MCP endpoint. Used as the OAuth resource identifier / JWT audience.
    public_url: str = "http://localhost:8000/mcp"
    stateless_http: bool = True  # no sticky sessions needed -> any replica can serve any request
    json_response: bool = True

    # --- Authorization (HTTP transport only; stdio is trusted via the local process boundary)
    auth_mode: AuthMode = "hs256"
    jwt_issuer: str = "https://auth.dev.local"
    jwt_audience: str | None = None  # defaults to public_url
    jwks_url: str | None = None
    jwt_algorithms: str = "RS256,ES256"
    dev_hs256_secret: SecretStr = SecretStr(DEV_HS256_SECRET)
    tenant_claim: str = "tenant"
    required_scopes: str = "kb:read"
    clock_skew_seconds: int = 30

    # Identity used for the stdio transport (one local user, e.g. Claude Desktop).
    stdio_tenant: str = "acme"
    stdio_scopes: str = "kb:read sql:read"

    # --- Abuse controls
    rate_limit_per_minute: int = Field(default=60, ge=1)
    rate_limit_burst: int = Field(default=20, ge=1)
    max_query_chars: int = 500

    # --- SQL guard
    sql_max_rows: int = Field(default=200, ge=1, le=10_000)
    sql_timeout_ms: int = Field(default=2000, ge=10)
    sql_max_query_chars: int = 4000
    sql_allowed_tables: str = "customers,orders,products,support_tickets"

    # --- Search
    search_default_k: int = 5
    search_max_k: int = 20
    # fastembed and local run on your CPU and need the `embeddings` extra.
    embedding_provider: Literal["hashing", "fastembed", "voyage"] = "hashing"
    embedding_model: str = "BAAI/bge-small-en-v1.5"  # fastembed only
    embedding_cache: Path | None = None  # SQLite file; saves embedding again after a restart
    reranker: Literal["none", "local"] = "none"
    rerank_model: str = "Xenova/ms-marco-MiniLM-L-6-v2"
    rerank_candidates: int = Field(default=20, ge=1, le=30)
    embedding_dim: int = 512
    voyage_api_key: SecretStr | None = None
    voyage_model: str = "voyage-3.5"
    rrf_k: int = 60

    # --- Observability
    log_json: bool = False
    audit_log_path: Path | None = None  # None -> structured JSON on stderr
    otel_enabled: bool = False
    otel_endpoint: str = "http://localhost:4317"

    @model_validator(mode="after")
    def _refuse_insecure_prod(self) -> Self:
        if self.env == "prod":
            if self.auth_mode == "none":
                raise ValueError("MCPKS_AUTH_MODE=none is not allowed when MCPKS_ENV=prod")
            if self.auth_mode == "hs256":
                # Also guarantees the built-in DEV_HS256_SECRET can never verify prod tokens.
                raise ValueError("hs256 is a development verifier; use MCPKS_AUTH_MODE=jwks in prod")
        if self.auth_mode == "jwks" and not self.jwks_url:
            raise ValueError("MCPKS_JWKS_URL is required when MCPKS_AUTH_MODE=jwks")
        return self

    # --- Derived values
    @property
    def audience(self) -> str:
        return self.jwt_audience or self.public_url

    @property
    def kb_dir(self) -> Path:
        return self.data_dir / "kb"

    @property
    def sql_dir(self) -> Path:
        return self.data_dir / "sql"

    def tenant_list(self) -> list[str]:
        return [t.strip() for t in self.tenants.split(",") if t.strip()]

    def allowed_tables(self) -> frozenset[str]:
        return frozenset(t.strip().lower() for t in self.sql_allowed_tables.split(",") if t.strip())

    def required_scope_list(self) -> list[str]:
        return self.required_scopes.split()

    def algorithm_list(self) -> list[str]:
        return [a.strip() for a in self.jwt_algorithms.split(",") if a.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
