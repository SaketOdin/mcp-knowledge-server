"""Bearer-token verification for the Streamable HTTP transport.

The MCP authorization spec makes an MCP server an OAuth 2.1 *resource server*: it validates
access tokens issued by a separate authorization server and advertises that server through
RFC 9728 Protected Resource Metadata. The SDK provides the plumbing (``AuthSettings``,
``RequireAuthMiddleware``, the ``/.well-known/oauth-protected-resource`` route and the
``WWW-Authenticate`` challenges); this module supplies the ``TokenVerifier``:

* ``JwtTokenVerifier`` validates JWT access tokens - signature (JWKS for RS256/ES256 in
  production, or a shared HS256 key for local development only), ``iss``, ``aud`` (must be
  this server, RFC 8707 audience binding, so tokens minted for other services are rejected),
  ``exp``/``nbf`` and the presence of a tenant claim that this deployment serves.

Tenant comes from the *token*, never from tool arguments, so a client cannot ask for another
tenant's data.
"""

from __future__ import annotations

import time
from typing import Any

import anyio
import jwt
import structlog
from mcp.server.auth.provider import AccessToken
from prometheus_client import Counter

from app.config import Settings
from app.domain import TENANT_RE, Principal

log = structlog.get_logger("auth")
AUTH_FAILURES = Counter("mcpks_auth_failures_total", "Rejected bearer tokens", ["reason"])


class JwtTokenVerifier:
    """Implements ``mcp.server.auth.provider.TokenVerifier``."""

    def __init__(self, settings: Settings) -> None:
        self._issuer = settings.jwt_issuer
        self._audience = settings.audience
        self._tenant_claim = settings.tenant_claim
        self._tenants = frozenset(settings.tenant_list())
        self._leeway = settings.clock_skew_seconds
        self._jwks: jwt.PyJWKClient | None = None
        self._hs_key: str | None = None
        if settings.auth_mode == "jwks":
            assert settings.jwks_url  # enforced by Settings validation
            self._jwks = jwt.PyJWKClient(settings.jwks_url, cache_keys=True, lifespan=300)
            self._algorithms = settings.algorithm_list()
        elif settings.auth_mode == "hs256":
            self._hs_key = settings.dev_hs256_secret.get_secret_value()
            self._algorithms = ["HS256"]
        else:
            raise ValueError("JwtTokenVerifier requires auth_mode 'jwks' or 'hs256'")

    async def _signing_key(self, token: str) -> Any:
        if self._jwks is not None:
            jwks = self._jwks
            # PyJWKClient does blocking HTTP (cached); keep it off the event loop.
            signing_key = await anyio.to_thread.run_sync(jwks.get_signing_key_from_jwt, token)
            return signing_key.key
        return self._hs_key

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            key = await self._signing_key(token)
            claims: dict[str, Any] = jwt.decode(
                token,
                key,
                algorithms=self._algorithms,  # explicit allowlist: blocks alg=none / alg confusion
                audience=self._audience,
                issuer=self._issuer,
                leeway=self._leeway,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.ExpiredSignatureError:
            return self._reject("expired")
        except jwt.InvalidAudienceError:
            return self._reject("audience")
        except jwt.InvalidIssuerError:
            return self._reject("issuer")
        except jwt.PyJWKClientError:
            return self._reject("jwks")
        except jwt.PyJWTError:
            return self._reject("invalid")

        tenant = claims.get(self._tenant_claim)
        if not isinstance(tenant, str) or not TENANT_RE.match(tenant) or tenant not in self._tenants:
            return self._reject("tenant")

        scope_claim = claims.get("scope", claims.get("scp", ""))
        scopes = scope_claim.split() if isinstance(scope_claim, str) else [str(s) for s in scope_claim]
        client_id = str(claims.get("client_id") or claims.get("azp") or claims["sub"])
        return AccessToken(
            token=token,
            client_id=client_id,
            scopes=scopes,
            expires_at=int(claims["exp"]),
            # PyJWT has already checked that `aud` contains this server; report it so the SDK's
            # `validate_token_resource` check passes as a second, independent audience check.
            resource=self._audience,
            subject=str(claims["sub"]),
            claims={"iss": claims["iss"], "tenant": tenant},
        )

    @staticmethod
    def _reject(reason: str) -> None:
        AUTH_FAILURES.labels(reason=reason).inc()
        log.info("token_rejected", reason=reason)
        return None


def principal_from_access_token(token: AccessToken) -> Principal | None:
    tenant = (token.claims or {}).get("tenant")
    if not isinstance(tenant, str):
        return None
    return Principal(
        tenant=tenant,
        client_id=token.client_id,
        subject=token.subject,
        scopes=frozenset(token.scopes),
        transport="http",
    )


def mint_dev_token(
    settings: Settings,
    *,
    tenant: str,
    scopes: str = "kb:read sql:read",
    subject: str = "dev-user",
    client_id: str = "dev-client",
    ttl_seconds: int = 3600,
    audience: str | None = None,
    issuer: str | None = None,
) -> str:
    """Issue an HS256 token signed with the *development* secret. Refused outside dev/test."""
    if settings.env == "prod" or settings.auth_mode != "hs256":
        raise RuntimeError("dev tokens can only be minted with MCPKS_AUTH_MODE=hs256 outside prod")
    now = int(time.time())
    claims = {
        "iss": issuer or settings.jwt_issuer,
        "aud": audience or settings.audience,
        "sub": subject,
        "client_id": client_id,
        settings.tenant_claim: tenant,
        "scope": scopes,
        "iat": now,
        "nbf": now,
        "exp": now + ttl_seconds,
    }
    return jwt.encode(claims, settings.dev_hs256_secret.get_secret_value(), algorithm="HS256")
