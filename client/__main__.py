"""CLI for the reference agent.

# spawn the server over stdio (no token needed; local identity from MCPKS_STDIO_TENANT)
mcpks-agent --stdio "How many days of annual leave do I get?"

# connect to a running HTTP server with a bearer token taken from the environment
MCPKS_TOKEN=$(mcpks-devtoken --tenant acme) mcpks-agent --url http://localhost:8000/mcp "..."

# offline: deterministic fake LLM (no ANTHROPIC_API_KEY needed)
mcpks-agent --stdio --llm fake "What does error PAY-5021 mean?"
"""

from __future__ import annotations

import argparse
import os
import sys

import anyio
from mcp import Client, StdioServerParameters
from mcp.client.oauth import BearerAuth

from client.agent import McpAgent
from client.llm import DEFAULT_MODEL, LLM, ClaudeLLM, FakeLLM


def build_client(args: argparse.Namespace) -> Client:
    if args.url:
        token = os.environ.get("MCPKS_TOKEN")
        if not token:
            sys.exit("set MCPKS_TOKEN to a bearer token (e.g. from `mcpks-devtoken --tenant acme`)")
        return Client(args.url, auth=BearerAuth(token))
    # Merged over the SDK's minimal default environment; secrets in our env are not forwarded.
    env = {k: v for k, v in os.environ.items() if k.startswith("MCPKS_") and k != "MCPKS_TOKEN"}
    return Client(
        StdioServerParameters(
            command=sys.executable, args=["-m", "app.main", "--transport", "stdio"], env=env
        )
    )


async def run(args: argparse.Namespace) -> None:
    llm: LLM = FakeLLM() if args.llm == "fake" else ClaudeLLM(args.model, args.effort)
    async with build_client(args) as mcp:
        agent = McpAgent(mcp, llm, max_steps=args.max_steps)
        result = await agent.ask(args.question)
    for t in result.tool_calls:
        print(f"-> {t.name}({t.arguments}){' [error]' if t.is_error else ''}", file=sys.stderr)
    print(result.answer)
    if result.citations:
        print(f"\nSources: {', '.join(f'kb://docs/{c}' for c in result.citations)}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Ask the MCP knowledge server a question")
    parser.add_argument("question")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--url", help="Streamable HTTP endpoint, e.g. http://localhost:8000/mcp")
    target.add_argument("--stdio", action="store_true", help="spawn the server over stdio (default)")
    parser.add_argument(
        "--llm", choices=["claude", "fake"], default=os.environ.get("MCPKS_CLIENT_LLM", "claude")
    )
    parser.add_argument("--model", default=os.environ.get("MCPKS_CLIENT_MODEL", DEFAULT_MODEL))
    parser.add_argument(
        "--effort",
        default=os.environ.get("MCPKS_CLIENT_EFFORT", "medium"),
        choices=["low", "medium", "high", "xhigh", "max"],
    )
    parser.add_argument("--max-steps", type=int, default=8)
    anyio.run(run, parser.parse_args(argv))


if __name__ == "__main__":
    main()
