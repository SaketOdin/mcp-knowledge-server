# ADR 0003: Resource-server auth, tenant from the token, per-replica rate limits

**Status:** Accepted

## Context
The MCP authorization spec models an HTTP MCP server as an OAuth 2.1 resource server. We serve
several tenants from one deployment and must bound cost per client.

## Decisions
1. **Validate, don't issue, tokens.** JWT access tokens from the company IdP, verified via JWKS
   (RS256/ES256). HS256 with a built-in secret exists for local development only; settings
   validation refuses it (and `auth_mode=none`) when `MCPKS_ENV=prod`.
2. **Audience binding.** `aud` must equal this server's public URL (RFC 8707 semantics), so a
   token for another internal API cannot be replayed here.
3. **Tenant from a token claim** (`tenant`, configurable). Tools have no tenant parameter.
4. **Scopes per capability**: `kb:read` (required at the transport) and `sql:read` (checked per tool).
   `kb:write` guards the HTTP document routes. It is not advertised in the resource metadata,
   because MCP clients request the scopes they find there.
5. **stdio = local trust.** No token; one identity from configuration, as the spec suggests.
6. **Rate limiting**: in-process token bucket keyed by `tenant:client_id`, behind a
   `RateLimiter` port.

## Consequences
* (+) SSO, MFA, revocation and offboarding come from the IdP; the server holds no secrets in
  jwks mode.
* (+) A prompt-injected model cannot widen its own access: identity and tenant are outside its reach.
* (-) JWTs cannot be revoked before expiry without introspection; keep lifetimes short
  (minutes) or add an RFC 7662 introspection verifier behind the same `TokenVerifier` interface.
* (-) Per-replica buckets allow up to N x the configured rate with N replicas. Fine as abuse
  protection; for strict quotas or billing, replace the adapter with a Redis Lua token bucket
  (atomic, shared) - no core changes needed.
