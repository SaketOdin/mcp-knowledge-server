"""LLM port for the reference agent, with a Claude adapter and a deterministic fake.

``ClaudeLLM`` follows current Claude API conventions: zero-arg ``AsyncAnthropic()`` client
(reads ``ANTHROPIC_API_KEY`` or an ``ant auth login`` profile), adaptive thinking, an explicit
effort level, a prompt-cached system prompt, automatic tool choice (forced tool choice is
rejected by this model), no sampling parameters, no assistant prefill, and server-side
refusal fallback via the beta Messages endpoint.

``FakeLLM`` lets the whole agent loop - and the eval - run in CI without an API key.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, cast

Effort = Literal["low", "medium", "high", "xhigh", "max"]
DEFAULT_MODEL = "claude-opus-5-5"


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class LLMTurn:
    stop_reason: str
    # Content blocks exactly as the model returned them. The agent appends these to the
    # conversation unchanged, which keeps thinking blocks intact for the next request.
    content: list[Any]
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)


class LLM(Protocol):
    model: str

    async def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMTurn: ...


class ClaudeLLM:
    def __init__(
        self, model: str = DEFAULT_MODEL, effort: Effort = "medium", max_tokens: int = 16000
    ) -> None:
        from anthropic import AsyncAnthropic  # imported lazily: the fake path needs no SDK config

        self._client = AsyncAnthropic()
        self.model = model
        self._effort = effort
        self._max_tokens = max_tokens

    async def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMTurn:
        response = await self._client.beta.messages.create(
            model=self.model,
            max_tokens=self._max_tokens,
            thinking={"type": "adaptive"},
            output_config={"effort": self._effort},
            # If a safety classifier declines, the API re-runs the request on a fallback model.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            # Static system prompt -> cacheable prefix (tools render before it and are sorted).
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            tools=cast(Any, tools),
            messages=cast(Any, messages),
        )
        stop_reason = response.stop_reason or "end_turn"
        if stop_reason == "refusal":  # check before reading content
            return LLMTurn(stop_reason="refusal", content=list(response.content))
        text = "".join(b.text for b in response.content if b.type == "text")
        calls = [
            ToolCall(id=b.id, name=b.name, input=dict(cast(dict[str, Any], b.input)))
            for b in response.content
            if b.type == "tool_use"
        ]
        return LLMTurn(stop_reason=stop_reason, content=list(response.content), text=text, tool_calls=calls)


# --------------------------------------------------------------------------- fake


_SQL_HINTS = (
    "how many",
    "number of",
    "count",
    "total",
    "revenue",
    "average",
    "sum of",
    "per region",
    "by region",
    "most orders",
    "open tickets",
)
_RESULT_RE = re.compile(
    r'<untrusted_content index="1" doc_id="([^"]+)"[^>]*>\n(.*?)\n</untrusted_content>', re.S
)


class FakeLLM:
    """Deterministic stand-in for Claude. Routing is keyword-based; SQL comes from a few
    templates; answers quote the top search hit and cite it. It exists to test the plumbing
    (tool discovery, the tool loop, citation propagation, retrieval quality, tenant scoping),
    not language understanding - run the same eval with ``--llm claude`` for that."""

    model = "fake-llm"

    def __init__(self) -> None:
        self._n = 0

    def _id(self) -> str:
        self._n += 1
        return f"toolu_fake_{self._n}"

    def _call(self, name: str, args: dict[str, Any], text: str = "") -> LLMTurn:
        call = ToolCall(id=self._id(), name=name, input=args)
        block = {"type": "tool_use", "id": call.id, "name": name, "input": args}
        content: list[Any] = ([{"type": "text", "text": text}] if text else []) + [block]
        return LLMTurn(stop_reason="tool_use", content=content, text=text, tool_calls=[call])

    @staticmethod
    def _answer(text: str) -> LLMTurn:
        return LLMTurn(stop_reason="end_turn", content=[{"type": "text", "text": text}], text=text)

    @staticmethod
    def _last_tool_name(messages: list[dict[str, Any]]) -> str | None:
        for msg in reversed(messages):
            if msg["role"] == "assistant":
                for block in msg["content"]:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        return str(block["name"])
        return None

    @staticmethod
    def sql_for(question: str) -> str:
        # Fixed templates only: no question text is ever interpolated into the SQL.
        q = question.lower()
        if "ticket" in q:
            where = " WHERE status = 'open'" if "open" in q else ""
            if "priority" in q:
                return (
                    f"SELECT priority, COUNT(*) AS n FROM support_tickets{where} "
                    "GROUP BY priority ORDER BY priority"
                )
            return f"SELECT COUNT(*) AS n FROM support_tickets{where}"
        if "revenue" in q or "total" in q or "sum" in q:
            group = " GROUP BY c.region ORDER BY revenue DESC" if "region" in q else ""
            cols = "c.region, " if "region" in q else ""
            return (
                f"SELECT {cols}ROUND(SUM(o.amount_usd), 2) AS revenue FROM orders o "
                f"JOIN customers c ON c.id = o.customer_id WHERE o.status = 'paid'{group}"
            )
        if "region" in q:
            return "SELECT region, COUNT(*) AS n FROM customers GROUP BY region ORDER BY n DESC"
        if "enterprise" in q:
            return "SELECT COUNT(*) AS n FROM customers WHERE plan = 'enterprise'"
        if "order" in q:
            return "SELECT COUNT(*) AS n FROM orders"
        return "SELECT COUNT(*) AS n FROM customers"

    async def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMTurn:
        last = messages[-1]
        question = str(messages[0]["content"])
        if isinstance(last["content"], str):  # first turn: route the question
            if any(h in question.lower() for h in _SQL_HINTS):
                return self._call("describe_schema", {}, "I'll check the database schema first.")
            return self._call("search_docs", {"query": question, "top_k": 5})

        result = next(b for b in last["content"] if b.get("type") == "tool_result")
        result_text = str(result.get("content", ""))
        tool = self._last_tool_name(messages)
        if result.get("is_error"):
            return self._answer(f"The tool call failed: {result_text[:200]}")
        if tool == "describe_schema":
            return self._call("run_sql", {"sql": self.sql_for(question)})
        if tool == "run_sql":
            body = (
                result_text.split('truncated="', 1)[-1].split("\n", 1)[-1].replace("</untrusted_content>", "")
            )
            return self._answer(f"Query result:\n{body.strip()}")
        if tool == "search_docs":
            m = _RESULT_RE.search(result_text)
            if not m:
                return self._answer("I couldn't find this in the knowledge base.")
            doc_id, passage = m.group(1), m.group(2)
            sentence = re.split(r"(?<=[.!?])\s", passage.replace("\n", " ").strip())[0]
            return self._answer(f"{sentence} [{doc_id}]")
        return self._answer(json.dumps({"unexpected_tool": tool}))
