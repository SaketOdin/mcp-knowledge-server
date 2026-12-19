"""End-to-end through the real MCP protocol stack using the SDK's in-process ``Client``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp import Client
from mcp.shared.exceptions import MCPError
from mcp_types import TextContent

from app.config import Settings
from app.container import Container
from app.security.audit import MemoryAuditSink
from app.security.ratelimit import TokenBucketLimiter
from app.server import build_mcp_server

from .conftest import make_settings, started_container


def _text(result: object) -> str:
    return "\n".join(b.text for b in result.content if isinstance(b, TextContent))  # type: ignore[attr-defined]


async def test_lists_tools_resources_and_prompts(container: Container) -> None:
    async with Client(build_mcp_server(container, http_auth=False)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert set(tools) == {"search_docs", "get_document", "run_sql", "describe_schema"}
        assert all(t.annotations and t.annotations.read_only_hint for t in tools.values())
        assert tools["search_docs"].input_schema["properties"]["query"]["maxLength"] == 500
        templates = (await client.list_resource_templates()).resource_templates
        assert [t.uri_template for t in templates] == ["kb://docs/{doc_id}"]
        prompts = {p.name for p in (await client.list_prompts()).prompts}
        assert prompts == {"answer_with_citations", "sql_analyst"}
        prompt = await client.get_prompt("answer_with_citations", {"question": "Leave days?"})
        assert "[doc_id]" in prompt.messages[0].content.text  # type: ignore[union-attr]


async def test_search_returns_delimited_cited_results(container: Container) -> None:
    async with Client(build_mcp_server(container, http_auth=False)) as client:
        result = await client.call_tool("search_docs", {"query": "What does PAY-5021 mean?", "top_k": 3})
    assert not result.is_error
    text = _text(result)
    assert text.startswith("The content below was retrieved from a data source")
    assert '<untrusted_content index="1" doc_id="incident-runbook"' in text
    first = result.structured_content["results"][0]
    assert first["uri"] == "kb://docs/incident-runbook#error-pay-5021"


async def test_run_sql_and_describe_schema(container: Container) -> None:
    async with Client(build_mcp_server(container, http_auth=False)) as client:
        schema = await client.call_tool("describe_schema", {})
        assert "employees_pii" not in _text(schema)
        ok = await client.call_tool(
            "run_sql", {"sql": "SELECT plan, COUNT(*) AS n FROM customers GROUP BY plan"}
        )
        assert not ok.is_error and ok.structured_content["columns"] == ["plan", "n"]
        bad = await client.call_tool("run_sql", {"sql": "SELECT 1; DROP TABLE customers"})
        assert bad.is_error and _text(bad).startswith("sql_rejected")


async def test_row_limit_is_enforced(container: Container) -> None:
    async with Client(build_mcp_server(container, http_auth=False)) as client:
        res = await client.call_tool("run_sql", {"sql": "SELECT id FROM orders", "max_rows": 10})
    assert res.structured_content["row_count"] == 10 and res.structured_content["truncated"]


async def test_injection_content_is_flagged_and_audited(container: Container, audit: MemoryAuditSink) -> None:
    async with Client(build_mcp_server(container, http_auth=False)) as client:
        res = await client.call_tool("get_document", {"doc_id": "partner-integration-notes"})
    assert 'injection_suspected="true"' in _text(res)
    assert audit.events[-1]["injection_suspected_docs"] == ["partner-integration-notes"]


async def test_resources_are_tenant_scoped(container: Container) -> None:
    async with Client(build_mcp_server(container, http_auth=False)) as client:
        index = json.loads((await client.read_resource("kb://index")).contents[0].text)  # type: ignore[union-attr]
        assert "security-policy" in {d["doc_id"] for d in index}
        assert "product-faq" not in {d["doc_id"] for d in index}  # globex document
        with pytest.raises(MCPError):
            await client.read_resource("kb://docs/product-faq")
        res = await client.call_tool("get_document", {"doc_id": "product-faq"})
        assert res.is_error and "not found" in _text(res)


async def test_missing_scope_is_denied(data_dir: Path, audit: MemoryAuditSink) -> None:
    settings = make_settings(data_dir, stdio_scopes="kb:read")
    container = await started_container(settings, audit=audit)
    async with Client(build_mcp_server(container, http_auth=False)) as client:
        res = await client.call_tool("run_sql", {"sql": "SELECT 1"})
    assert res.is_error and "sql:read" in _text(res)
    assert audit.events[-1]["outcome"] == "denied"


async def test_rate_limit_per_client(settings: Settings, audit: MemoryAuditSink) -> None:
    container = await started_container(
        settings, audit=audit, limiter=TokenBucketLimiter(per_minute=1, burst=2)
    )
    async with Client(build_mcp_server(container, http_auth=False)) as client:
        results = [await client.call_tool("describe_schema", {}) for _ in range(3)]
    assert [r.is_error for r in results] == [False, False, True]
    assert "rate limit" in _text(results[2])
    assert [e["outcome"] for e in audit.events] == ["ok", "ok", "rate_limited"]


async def test_every_call_is_audited_including_invalid_ones(
    container: Container, audit: MemoryAuditSink
) -> None:
    async with Client(build_mcp_server(container, http_auth=False)) as client:
        await client.call_tool("search_docs", {"query": "password length"})
        await client.call_tool("search_docs", {"query": "x" * 600})  # fails schema validation
        await client.call_tool("drop_everything", {})  # unknown tool
        await client.call_tool("run_sql", {"sql": "PRAGMA query_only = OFF"})
    outcomes = [(e["target"], e["outcome"]) for e in audit.events]
    assert outcomes == [
        ("search_docs", "ok"),
        ("search_docs", "error"),
        ("drop_everything", "error"),
        ("run_sql", "rejected"),
    ]
    for event in audit.events:
        assert event["tenant"] == "acme" and event["client_id"] == "local-inproc"
        assert isinstance(event["duration_ms"], float)
