"""Entry point: ``mcp-knowledge-server --transport stdio|http``."""

from __future__ import annotations

import argparse

import anyio
import structlog

from app.config import Settings
from app.container import Container, build_container
from app.observability import configure_logging, configure_tracing
from app.server import build_mcp_server

log = structlog.get_logger("main")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="MCP knowledge server")
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    parser.add_argument("--host", default=None, help="HTTP bind address (default MCPKS_HOST)")
    parser.add_argument("--port", type=int, default=None, help="HTTP port (default MCPKS_PORT)")
    return parser.parse_args(argv)


async def serve(settings: Settings, transport: str) -> None:
    container = build_container(settings, "http" if transport == "http" else "stdio")
    await container.start()
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(container.watch)
        await _serve(container, transport)
        tasks.cancel_scope.cancel()


async def _serve(container: Container, transport: str) -> None:
    settings = container.settings
    if transport == "stdio":
        server = build_mcp_server(container, http_auth=False)
        log.info("serving", transport="stdio", tenant=settings.stdio_tenant)
        await server.run_stdio_async()
        return

    http_auth = settings.auth_mode != "none"
    if not http_auth:
        if settings.env != "dev":
            raise SystemExit("refusing to serve HTTP without auth outside MCPKS_ENV=dev")
        log.warning("http_auth_disabled", detail="DEV ONLY: every caller acts as the stdio identity")
    server = build_mcp_server(container, http_auth=http_auth)
    log.info(
        "serving",
        transport="streamable-http",
        host=settings.host,
        port=settings.port,
        auth=settings.auth_mode,
        public_url=settings.public_url,
    )
    await server.run_streamable_http_async(
        host=settings.host,
        port=settings.port,
        stateless_http=settings.stateless_http,
        json_response=settings.json_response,
    )


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    overrides: dict[str, object] = {}
    if args.host:
        overrides["host"] = args.host
    if args.port:
        overrides["port"] = args.port
    settings = Settings(**overrides)  # type: ignore[arg-type]
    configure_logging(json_logs=settings.log_json or settings.env == "prod")
    if settings.otel_enabled:
        configure_tracing(settings.service_name, settings.otel_endpoint)
    anyio.run(serve, settings, args.transport)


if __name__ == "__main__":
    main()
