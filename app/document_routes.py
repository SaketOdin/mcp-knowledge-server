"""HTTP routes for people and pipelines that manage documents: list, upload, delete.

These are ordinary HTTP routes, not MCP tools, on purpose. Documents are untrusted input to
the model; if the model could also write them, one injected instruction could plant text that
every later question reads. Changing documents needs the separate ``kb:write`` scope.

The SDK does not put custom routes behind its bearer middleware, so ``_guarded`` does the
whole job here: verify the token, check the scope, rate limit, audit, count.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import structlog
from mcp.server.mcpserver import MCPServer
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response

from app.container import Container
from app.domain import DomainError, Principal
from app.knowledge.library import StoredDocument
from app.observability import DOCUMENT_REQUESTS, RATE_LIMITED
from app.security.auth import principal_from_access_token
from app.security.injection import looks_like_injection
from app.services import SCOPE_KB, SCOPE_KB_WRITE, require_scope

log = structlog.get_logger("documents")
_STATUS = {
    "permission_denied": 403,
    "invalid_input": 422,
    "not_found": 404,
    "unavailable": 503,
}
_OUTCOME = {"permission_denied": "denied", "invalid_input": "rejected"}

Detail = dict[str, Any]
Handler = Callable[[Request, Principal, Detail], Awaitable[Response]]


def _describe(d: StoredDocument) -> dict[str, Any]:
    return {
        "doc_id": d.doc.doc_id,
        "title": d.doc.title,
        "uri": d.doc.uri,
        "filename": d.filename,
        "chunks": d.chunks,
        "updated_at": d.updated_at.isoformat(),
        "warning": d.doc.warning,
    }


def _error(status: int, code: str, message: str, **headers: str) -> Response:
    return JSONResponse({"error": code, "message": message}, status_code=status, headers=headers)


def add_document_routes(mcp: MCPServer[Any], container: Container) -> None:
    library = container.library
    max_bytes = container.settings.max_upload_mb * 1024 * 1024

    async def authenticate(request: Request) -> Principal | None:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token or container.token_verifier is None:
            return None
        verified = await container.token_verifier.verify_token(token.strip())
        return principal_from_access_token(verified) if verified else None

    def guarded(action: str, scope: str, handler: Handler) -> Callable[[Request], Awaitable[Response]]:
        async def endpoint(request: Request) -> Response:
            started = time.perf_counter()
            principal = await authenticate(request)
            detail: Detail = {}

            def finish(outcome: str, **extra: Any) -> None:
                DOCUMENT_REQUESTS.labels(action=action, outcome=outcome).inc()
                container.audit.emit(
                    {
                        "event": "audit",
                        "call_id": uuid.uuid4().hex[:16],
                        "method": f"documents/{action}",
                        "target": next(iter(request.path_params.values()), "")[:200],
                        "tenant": principal.tenant if principal else None,
                        "client_id": principal.client_id if principal else None,
                        "subject": principal.subject if principal else None,
                        "transport": "http",
                        "outcome": outcome,
                        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                        **detail,
                        **extra,
                    }
                )

            if principal is None:
                finish("denied", reason="unauthenticated")
                challenge = {"WWW-Authenticate": 'Bearer error="invalid_token"'}
                return _error(401, "unauthenticated", "a valid bearer token is required", **challenge)
            allowed, retry_after = container.limiter.try_acquire(principal.rate_limit_key)
            if not allowed:
                RATE_LIMITED.labels(method=f"documents/{action}").inc()
                finish("rate_limited", retry_after_s=retry_after)
                wait = {"Retry-After": str(int(retry_after) + 1)}
                return _error(429, "rate_limited", f"retry after {retry_after} s", **wait)
            try:
                require_scope(principal, scope)
                response = await handler(request, principal, detail)
            except DomainError as exc:
                finish(_OUTCOME.get(exc.code, "error"), error_code=exc.code)
                return _error(_STATUS.get(exc.code, 500), exc.code, str(exc))
            except ClientDisconnect:
                finish("error", error="ClientDisconnect")
                raise
            except Exception as exc:
                log.exception("document_request_failed", action=action)
                finish("error", error=type(exc).__name__)
                return _error(500, "error", "internal error")
            finish("ok" if response.status_code < 400 else "rejected")
            return response

        return endpoint

    async def list_documents(_: Request, principal: Principal, __: Detail) -> Response:
        return JSONResponse(
            {
                "documents": [_describe(d) for d in library.list_documents(principal.tenant)],
                # Files in the folder that could not be read, so they don't go missing silently.
                "problems": library.problems(principal.tenant),
            }
        )

    async def put_document(request: Request, principal: Principal, detail: Detail) -> Response:
        data = bytearray()
        async for part in request.stream():  # stop reading at the limit, whatever the headers say
            data += part
            if len(data) > max_bytes:
                limit = container.settings.max_upload_mb
                return _error(413, "too_large", f"the file is larger than {limit} MB")
        document, status = await library.put(principal.tenant, request.path_params["filename"], bytes(data))
        suspected = looks_like_injection(document.doc.text)
        detail.update(doc_ids=[document.doc.doc_id], status=status, bytes=len(data))
        if suspected:
            detail["injection_suspected_docs"] = [document.doc.doc_id]
        return JSONResponse(
            {"document": _describe(document), "status": status, "injection_suspected": suspected},
            status_code=201 if status == "created" else 200,
        )

    async def delete_document(request: Request, principal: Principal, detail: Detail) -> Response:
        doc_id = request.path_params["doc_id"]
        await library.delete(principal.tenant, doc_id)
        detail["doc_ids"] = [doc_id]
        return Response(status_code=204)

    mcp.custom_route("/v1/documents", methods=["GET"])(guarded("list", SCOPE_KB, list_documents))
    mcp.custom_route("/v1/documents/{filename}", methods=["PUT"])(
        guarded("put", SCOPE_KB_WRITE, put_document)
    )
    mcp.custom_route("/v1/documents/{doc_id}", methods=["DELETE"])(
        guarded("delete", SCOPE_KB_WRITE, delete_document)
    )
