"""Streamable HTTP transport with bearer auth, driven through the real ASGI app.

The SDK's ``streamable_http_client`` talks to the Starlette app over httpx2's ASGI transport,
so the full stack runs: SDK bearer middleware -> our JWT verifier -> guard middleware ->
tools. Stateless + JSON-response mode (the production setting) keeps it deterministic.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_types import TextContent
from starlette.applications import Starlette

from app.security.audit import MemoryAuditSink
from app.security.auth import mint_dev_token
from app.server import build_mcp_server

from .conftest import make_settings, started_container

BASE = "http://localhost:8000"


@asynccontextmanager
async def http_stack(data_dir: Path) -> AsyncIterator[tuple[Starlette, Any, MemoryAuditSink]]:
    # A context manager rather than a yield-fixture: the session manager's task group must be
    # entered and exited in the same task, which pytest-asyncio fixtures do not guarantee.
    settings = make_settings(data_dir, auth_mode="hs256")
    audit = MemoryAuditSink()
    container = await started_container(settings, transport="http", audit=audit)
    server = build_mcp_server(container, http_auth=True)
    app = server.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")  # noqa: S104
    async with server.session_manager.run():
        yield app, settings, audit


@asynccontextmanager
async def mcp_client(app: Starlette, token: str | None) -> AsyncIterator[Client]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with (
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE, headers=headers) as http,
        Client(streamable_http_client(f"{BASE}/mcp", http_client=http)) as client,
    ):
        yield client


async def raw_post(app: Starlette, token: str | None) -> httpx2.Response:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE) as http:
        return await http.post(
            "/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )


def _text(result: Any) -> str:
    return "\n".join(b.text for b in result.content if isinstance(b, TextContent))


async def test_missing_token_gets_401_with_resource_metadata(data_dir: Path) -> None:
    async with http_stack(data_dir) as (app, _, _):
        resp = await raw_post(app, None)
        assert resp.status_code == 401
        assert "resource_metadata=" in resp.headers["www-authenticate"]


async def test_invalid_token_gets_401(data_dir: Path) -> None:
    async with http_stack(data_dir) as (app, _, _):
        assert (await raw_post(app, "not-a-jwt")).status_code == 401


async def test_token_for_another_audience_is_rejected(data_dir: Path) -> None:
    async with http_stack(data_dir) as (app, settings, _):
        token = mint_dev_token(settings, tenant="acme", audience="https://other-service.example/mcp")
        assert (await raw_post(app, token)).status_code == 401


async def test_token_without_required_scope_gets_403(data_dir: Path) -> None:
    async with http_stack(data_dir) as (app, settings, _):
        resp = await raw_post(app, mint_dev_token(settings, tenant="acme", scopes="profile"))
        assert resp.status_code == 403
        assert 'error="insufficient_scope"' in resp.headers["www-authenticate"]


async def test_protected_resource_metadata_is_published(data_dir: Path) -> None:
    async with http_stack(data_dir) as (app, settings, _):
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE) as http:
            meta = (await http.get("/.well-known/oauth-protected-resource/mcp")).json()
            health = await http.get("/healthz")
            metrics = await http.get("/metrics")
        assert meta["resource"] == settings.public_url
        assert meta["authorization_servers"] == [settings.jwt_issuer]
        assert set(meta["scopes_supported"]) == {"kb:read", "sql:read"}
        assert health.status_code == 200
        assert "mcpks_tool_calls_total" in metrics.text


async def test_tenant_comes_from_the_token(data_dir: Path) -> None:
    async with http_stack(data_dir) as (app, settings, audit):
        async with mcp_client(app, mint_dev_token(settings, tenant="acme", client_id="acme-app")) as client:
            acme = await client.call_tool("search_docs", {"query": "meal allowance per diem"})
        async with mcp_client(
            app, mint_dev_token(settings, tenant="globex", client_id="globex-app")
        ) as client:
            globex = await client.call_tool("search_docs", {"query": "meal allowance per diem"})
            hidden = await client.call_tool("get_document", {"doc_id": "security-policy"})  # acme-only doc

        acme_docs = {r["doc_id"] for r in acme.structured_content["results"]}
        globex_docs = {r["doc_id"] for r in globex.structured_content["results"]}
        assert "expense-policy" in acme_docs and "travel-policy" not in acme_docs
        assert "travel-policy" in globex_docs and "expense-policy" not in globex_docs
        assert hidden.is_error and "not found" in _text(hidden)

        by_client = {e["client_id"]: e for e in audit.events}
        assert by_client["acme-app"]["tenant"] == "acme" and by_client["acme-app"]["transport"] == "http"
        assert by_client["globex-app"]["tenant"] == "globex"
        assert by_client["globex-app"]["subject"] == "dev-user"


async def test_sql_requires_sql_scope_over_http(data_dir: Path) -> None:
    async with http_stack(data_dir) as (app, settings, audit):
        async with mcp_client(app, mint_dev_token(settings, tenant="acme", scopes="kb:read")) as client:
            res = await client.call_tool("run_sql", {"sql": "SELECT COUNT(*) FROM customers"})
        assert res.is_error and "sql:read" in _text(res)
        assert audit.events[-1]["outcome"] == "denied"


async def test_bearer_token_never_reaches_the_audit_log(data_dir: Path) -> None:
    async with http_stack(data_dir) as (app, settings, audit):
        token = mint_dev_token(settings, tenant="acme")
        async with mcp_client(app, token) as client:
            await client.call_tool("search_docs", {"query": f"my token is {token}"})
        assert token not in repr(audit.events)
