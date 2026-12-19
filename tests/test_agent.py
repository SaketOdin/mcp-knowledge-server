"""Reference agent loop against the in-process server (no API key needed)."""

from __future__ import annotations

from typing import Any

from mcp import Client

from app.container import Container
from app.security.audit import MemoryAuditSink
from app.server import build_mcp_server
from client.agent import McpAgent
from client.llm import FakeLLM, LLMTurn, ToolCall


class ScriptedLLM:
    """Replays fixed turns and records what it was sent."""

    model = "scripted"

    def __init__(self, turns: list[LLMTurn]) -> None:
        self._turns = turns
        self.requests: list[list[dict[str, Any]]] = []

    async def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMTurn:
        self.requests.append([dict(m) for m in messages])
        return self._turns.pop(0)


def _tool_turn(name: str, args: dict[str, Any]) -> LLMTurn:
    call = ToolCall(id="toolu_1", name=name, input=args)
    thinking = {"type": "thinking", "thinking": "", "signature": "sig-abc"}
    return LLMTurn(
        stop_reason="tool_use",
        tool_calls=[call],
        content=[thinking, {"type": "tool_use", "id": call.id, "name": name, "input": args}],
    )


async def test_doc_question_uses_search_and_cites(container: Container) -> None:
    async with Client(build_mcp_server(container, http_auth=False)) as mcp:
        result = await McpAgent(mcp, FakeLLM()).ask("What does error PAY-5021 mean?")
    assert result.tools_used == ["search_docs"]
    assert result.citations == ["incident-runbook"]
    assert "TLS client certificate" in result.answer


async def test_numeric_question_uses_schema_then_sql(container: Container) -> None:
    async with Client(build_mcp_server(container, http_auth=False)) as mcp:
        result = await McpAgent(mcp, FakeLLM()).ask("How many open support tickets are there?")
    assert result.tools_used == ["describe_schema", "run_sql"]
    assert not any(t.is_error for t in result.tool_calls)


async def test_invalid_tool_input_is_not_executed(container: Container, audit: MemoryAuditSink) -> None:
    llm = ScriptedLLM(
        [
            _tool_turn("search_docs", {"query": 42}),
            LLMTurn(stop_reason="end_turn", content=[{"type": "text", "text": "sorry"}], text="sorry"),
        ]
    )
    async with Client(build_mcp_server(container, http_auth=False)) as mcp:
        result = await McpAgent(mcp, llm).ask("anything")
    assert result.tool_calls[0].is_error and "invalid arguments" in result.tool_calls[0].output
    assert audit.events == []  # rejected client-side: never reached the server


async def test_thinking_blocks_are_passed_back_unchanged(container: Container) -> None:
    first = _tool_turn("describe_schema", {})
    llm = ScriptedLLM(
        [first, LLMTurn(stop_reason="end_turn", content=[{"type": "text", "text": "ok"}], text="ok")]
    )
    async with Client(build_mcp_server(container, http_auth=False)) as mcp:
        await McpAgent(mcp, llm).ask("schema?")
    second_request = llm.requests[1]
    assert second_request[1] == {"role": "assistant", "content": first.content}
    assert second_request[2]["content"][0]["type"] == "tool_result"


async def test_refusal_is_handled_before_reading_content(container: Container) -> None:
    llm = ScriptedLLM([LLMTurn(stop_reason="refusal", content=[])])
    async with Client(build_mcp_server(container, http_auth=False)) as mcp:
        result = await McpAgent(mcp, llm).ask("something disallowed")
    assert result.stop_reason == "refusal" and result.tool_calls == []


async def test_step_limit(container: Container) -> None:
    llm = ScriptedLLM([_tool_turn("describe_schema", {}) for _ in range(3)])
    async with Client(build_mcp_server(container, http_auth=False)) as mcp:
        result = await McpAgent(mcp, llm, max_steps=3).ask("loop forever")
    assert result.stop_reason == "max_steps" and len(result.tool_calls) == 3
