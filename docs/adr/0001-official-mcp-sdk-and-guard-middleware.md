# ADR 0001: Build on the official MCP SDK; enforce policy in one guard middleware

**Status:** Accepted

## Context
We need stdio and Streamable HTTP transports, JSON-schema generation for tools, OAuth
resource-server plumbing (protected-resource metadata, `WWW-Authenticate` challenges, scope
checks) and a single place where every tool call is authenticated, rate-limited, timed and
audited. The installed SDK is `mcp` 2.4 (FastMCP was renamed `MCPServer` in 2.x; server
middleware is marked provisional).

## Options
1. Hand-roll JSON-RPC over Starlette.
2. Official SDK; wrap each tool function in a decorator that does auth/limits/audit.
3. Official SDK; do auth/limits/audit in SDK **server middleware**, keep tools thin.

## Decision
Option 3. Auth token validation stays in the SDK's HTTP middleware (with our `TokenVerifier`);
`GuardMiddleware` handles `tools/call` and `resources/read`; services do scope and tenant checks.

## Consequences
* (+) Middleware runs before argument validation and tool lookup, so malformed and
  unknown-tool calls are audited too - a decorator would never see them.
* (+) Protocol compliance (discovery, version negotiation, challenges) is the SDK's job.
* (+) Tools are 1-3 lines; policy is testable in isolation.
* (-) Server middleware is provisional in the 2.x SDK; a minor release may change its
  signature. Mitigation: it is one ~100-line class with end-to-end tests that would fail loudly.
* (-) Tool schemas are generated from annotations at registration time, so `server.py` must
  not use `from __future__ import annotations` (documented in the file).
