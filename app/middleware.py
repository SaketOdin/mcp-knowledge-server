"""Protocol-level guard: one choke point for every ``tools/call`` and ``resources/read``.

Registered as MCP SDK *server middleware*, so it runs before argument validation and tool
lookup. That matters for the audit trail: calls to unknown tools and calls with malformed
arguments are recorded too, not just the ones that reach a handler.

Per call it: resolves the ``Principal`` -> applies the per-client rate limit -> exposes the
principal to the tool layer via a context variable -> times the call -> classifies the
outcome -> updates Prometheus metrics -> writes exactly one audit event.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any

import structlog
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.shared.exceptions import MCPError
from mcp_types import INVALID_REQUEST, CallToolResult, TextContent

from app.domain import CallRecord, Principal
from app.observability import RATE_LIMITED, RESOURCE_READS, TOOL_CALLS, TOOL_LATENCY
from app.ports import AuditSink, RateLimiter
from app.security.auth import principal_from_access_token

log = structlog.get_logger("guard")

current_principal: ContextVar[Principal | None] = ContextVar("mcpks_principal", default=None)
current_record: ContextVar[CallRecord | None] = ContextVar("mcpks_call_record", default=None)

GUARDED_METHODS = frozenset({"tools/call", "resources/read"})
_OUTCOME_BY_CODE = {
    "permission_denied": "denied",
    "invalid_input": "rejected",
    "sql_rejected": "rejected",
    "not_found": "error",
    "timeout": "timeout",
    "rate_limited": "rate_limited",
}


class PrincipalResolver:
    """HTTP: identity comes from the verified bearer token (set by the SDK's auth middleware).
    stdio / in-process: the single local identity configured for this process, if any."""

    def __init__(self, local: Principal | None) -> None:
        self._local = local

    def __call__(self) -> Principal | None:
        token = get_access_token()
        if token is not None:
            return principal_from_access_token(token)
        return self._local


def _is_error(result: HandlerResult) -> bool:
    if isinstance(result, dict):
        return bool(result.get("isError") or result.get("is_error"))
    return bool(getattr(result, "is_error", False))


class GuardMiddleware:
    def __init__(
        self,
        resolve: Callable[[], Principal | None],
        limiter: RateLimiter,
        audit: AuditSink,
        known_tools: frozenset[str] = frozenset(),
    ) -> None:
        self._resolve = resolve
        self._limiter = limiter
        self._audit = audit
        # Metric labels must have bounded cardinality: a client can send any tool name.
        self._known_tools = known_tools

    async def __call__(self, ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
        if ctx.method not in GUARDED_METHODS:
            return await call_next(ctx)

        params = dict(ctx.params or {})
        is_tool = ctx.method == "tools/call"
        target = str(params.get("name") if is_tool else params.get("uri"))[:200]
        label = target if target in self._known_tools else "_unknown"
        call_id = uuid.uuid4().hex[:16]
        principal = self._resolve()
        event: dict[str, Any] = {
            "event": "audit",
            "call_id": call_id,
            "method": ctx.method,
            "target": target,
            "request_id": None if ctx.request_id is None else str(ctx.request_id),
            "tenant": principal.tenant if principal else None,
            "client_id": principal.client_id if principal else None,
            "subject": principal.subject if principal else None,
            "transport": principal.transport if principal else None,
        }
        if is_tool:
            event["arguments"] = params.get("arguments") or {}
        started = time.perf_counter()

        def finish(outcome: str, **extra: Any) -> None:
            elapsed = time.perf_counter() - started
            if is_tool:
                TOOL_CALLS.labels(tool=label, outcome=outcome).inc()
                TOOL_LATENCY.labels(tool=label).observe(elapsed)
            else:
                RESOURCE_READS.labels(outcome=outcome).inc()
            self._audit.emit({**event, "outcome": outcome, "duration_ms": round(elapsed * 1000, 2), **extra})

        if principal is None:
            finish("denied", reason="unauthenticated")
            return self._refuse(is_tool, "authentication required")

        allowed, retry_after = self._limiter.try_acquire(principal.rate_limit_key)
        if not allowed:
            RATE_LIMITED.labels(method=ctx.method).inc()
            finish("rate_limited", retry_after_s=retry_after)
            return self._refuse(is_tool, f"rate limit exceeded; retry after {retry_after} s")

        record = CallRecord(tool=target)
        p_token = current_principal.set(principal)
        r_token = current_record.set(record)
        try:
            result = await call_next(ctx)
        except MCPError as exc:
            finish("error", error=exc.error.message[:200])
            raise
        except Exception as exc:
            finish("error", error=type(exc).__name__)
            raise
        finally:
            current_principal.reset(p_token)
            current_record.reset(r_token)

        if record.error_code:
            outcome = _OUTCOME_BY_CODE.get(record.error_code, "error")
        else:
            outcome = "error" if _is_error(result) else "ok"
        finish(outcome, error_code=record.error_code, **record.detail)
        return result

    @staticmethod
    def _refuse(is_tool: bool, message: str) -> HandlerResult:
        if is_tool:
            return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)
        raise MCPError(code=INVALID_REQUEST, message=message)
