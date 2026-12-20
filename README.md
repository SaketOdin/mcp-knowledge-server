# MCP Knowledge Server

A security-first **Model Context Protocol (MCP) server** that gives AI clients (Claude
Desktop, Claude Code, any MCP client) governed access to a company **knowledge base** and a
**read-only SQL analytics database**, plus a small **reference agent** that answers questions
with Claude through the server's tools.

The point of the project is the part most MCP demos skip: **what it takes to let an LLM touch
company data safely** - OAuth bearer auth, per-tenant scoping, a parser-based SQL guard,
rate limiting, an audit trail of every tool call, prompt-injection hygiene and secrets
redaction - with tests and an eval gate in CI.

![CI](https://github.com/SaketOdin/mcp-knowledge-server/actions/workflows/ci.yml/badge.svg)
![Python](https://img.shields.io/badge/python-3.12%2B-blue)
![MCP SDK](https://img.shields.io/badge/mcp-2.x-purple)
![License](https://img.shields.io/badge/license-MIT-green)

## Highlights

| Area | What's implemented |
|---|---|
| **MCP surface** | Tools `search_docs`, `get_document`, `run_sql`, `describe_schema`; resources `kb://index` and `kb://docs/{doc_id}`; prompts `answer_with_citations`, `sql_analyst`. Built on the official Python SDK (`mcp` 2.x `MCPServer`) |
| **Transports** | stdio (local, e.g. Claude Desktop) and Streamable HTTP (stateless + JSON responses, so any replica serves any request) |
| **AuthN / AuthZ** | OAuth 2.1 resource-server model from the MCP spec: JWT bearer tokens verified via JWKS (RS256/ES256) or a dev-only HS256 key; `iss`/`aud`/`exp` checks, audience bound to this server (RFC 8707), RFC 9728 protected-resource metadata, per-tool scopes (`kb:read`, `sql:read`) |
| **Tenant isolation** | Tenant comes from the token, never from tool arguments. Separate search index per tenant, separate SQLite file per tenant, "not found" responses that don't reveal other tenants' ids |
| **SQL safety** | Three independent layers: sqlglot AST allowlist (one SELECT, no writes anywhere incl. CTEs, no PRAGMA/ATTACH, table allowlist, no dangerous functions), `mode=ro` + `query_only` connection, SQLite authorizer callback. Plus statement timeout and row cap |
| **Abuse controls** | Per-client token-bucket rate limit, input validation in the JSON schema *and* the service layer, bounded metric cardinality |
| **Audit** | One structured JSON event per tool call / resource read - who, what, outcome, latency, which documents were exposed - including rejected, unknown-tool and malformed calls |
| **Injection hygiene** | Tool output wrapped in escaped `<untrusted_content>` elements with provenance, a fixed "data, not instructions" notice, and heuristic flagging (logged, metered, never silently dropped) |
| **Secrets** | Redaction processor on every log line and audit event (bearer tokens, JWTs, API keys, private keys, `password=`...); prod refuses dev auth modes at startup |
| **Observability** | structlog JSON logs (stderr, so stdio stays clean), Prometheus metrics, OpenTelemetry spans (the SDK emits them; `MCPKS_OTEL_ENABLED` ships them over OTLP) |
| **Quality** | 124 tests (SQL-guard bypass corpus, auth, rate limiting, in-process MCP end-to-end, real HTTP auth stack, agent loop) and an eval gate that runs without an API key |

## Architecture

```mermaid
flowchart LR
    subgraph Clients
      CD[Claude Desktop / Claude Code]
      AG[Reference agent<br/>client/]
    end
    CD -- stdio --> T
    AG -- Streamable HTTP + Bearer JWT --> T
    IDP[(OAuth / OIDC provider<br/>JWKS)] -. public keys .-> T
    subgraph Server["MCP Knowledge Server"]
      T[SDK transport +<br/>bearer auth] --> G[Guard middleware<br/>principal · rate limit · audit · metrics]
      G --> TL[Tools / resources / prompts]
      TL --> S[KnowledgeService<br/>scopes · tenant scoping · validation]
      S --> KB[Hybrid search index<br/>BM25 + embeddings, per tenant]
      S --> SG[SQL guard<br/>sqlglot allowlist] --> DB[(SQLite per tenant<br/>read-only + authorizer)]
    end
    G --> AU[(Audit log JSON)]
    G --> PM[Prometheus /metrics]
```

Full design, request flows, threat model and failure modes: **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** ·
decisions: [docs/adr](docs/adr) · interview prep: [docs/INTERVIEW_GUIDE.md](docs/INTERVIEW_GUIDE.md)

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest -q                     # 124 tests, ~10 s
python -m evals.run_eval      # eval gate with a deterministic fake LLM (no API key)

# Ask a question through the real stdio transport, offline:
mcpks-agent --stdio --llm fake "What does error PAY-5021 mean?"

# ...or with Claude (needs credentials: `ant auth login`, or set ANTHROPIC_API_KEY):
mcpks-agent --stdio "Which expenses need director approval?"
```

### Run the HTTP server with auth

```bash
mcp-knowledge-server --transport http          # http://localhost:8000/mcp, dev HS256 verifier
export MCPKS_TOKEN=$(mcpks-devtoken --tenant acme --scopes "kb:read sql:read")
mcpks-agent --url http://localhost:8000/mcp "How many open support tickets are there?"

curl -i -X POST localhost:8000/mcp -d '{}'     # 401 + WWW-Authenticate with resource_metadata
curl localhost:8000/.well-known/oauth-protected-resource/mcp
curl localhost:8000/metrics
```

`mcpks-devtoken` signs with a clearly-labelled development secret and refuses to run when
`MCPKS_ENV=prod` or `MCPKS_AUTH_MODE` is not `hs256`. In production set
`MCPKS_AUTH_MODE=jwks` and point `MCPKS_JWKS_URL`/`MCPKS_JWT_ISSUER` at your identity provider.

### Docker

```bash
docker compose up --build     # server + Jaeger (http://localhost:16686) + Prometheus (http://localhost:9090)
```

The image (`ghcr.io/saketodin/mcp-knowledge-server`) is multi-stage, runs as a non-root user and
works with a read-only root filesystem; the sample databases are baked in at build time.

## Connect it to Claude

### Claude Desktop (stdio)

Add to `claude_desktop_config.json` (Settings -> Developer -> Edit Config), using absolute paths:

```json
{
  "mcpServers": {
    "company-kb": {
      "command": "/absolute/path/to/.venv/bin/mcp-knowledge-server",
      "args": ["--transport", "stdio"],
      "env": {
        "MCPKS_DATA_DIR": "/absolute/path/to/mcp-knowledge-server/data",
        "MCPKS_STDIO_TENANT": "acme"
      }
    }
  }
}
```

Over stdio there is no network listener and no token: the server trusts the local process
boundary and acts as the single identity configured by `MCPKS_STDIO_TENANT` / `MCPKS_STDIO_SCOPES`
(this is what the MCP spec recommends for stdio - credentials come from the environment).

### Claude Code

```bash
# local, stdio
claude mcp add company-kb --env MCPKS_DATA_DIR="$PWD/data" -- mcp-knowledge-server --transport stdio

# remote, Streamable HTTP with a bearer token
claude mcp add --transport http company-kb http://localhost:8000/mcp \
  --header "Authorization: Bearer $MCPKS_TOKEN"
```

(Flags as of the Claude Code CLI I used; check `claude mcp add --help` if they have moved.)

## Security model in one table

| Threat | Control | Where |
|---|---|---|
| Unauthenticated access over HTTP | SDK `RequireAuthMiddleware` + JWT verifier; 401 with RFC 9728 metadata | `app/security/auth.py`, `app/server.py` |
| Token minted for another service | Audience must equal `MCPKS_PUBLIC_URL`; also re-checked by the SDK (`validate_token_resource`) | `auth.py` |
| `alg=none` / algorithm confusion | Explicit algorithm allowlist per mode | `auth.py`, `tests/test_auth.py` |
| Cross-tenant data access | Tenant from token claim; per-tenant index and DB file; no tenant parameter on any tool | `services.py`, `sqlite.py` |
| Over-privileged clients | Per-capability scopes (`kb:read`, `sql:read`) checked in the service layer | `services.py` |
| SQL writes / exfiltration | AST allowlist -> read-only connection -> authorizer; timeout; row cap; table allowlist hides `employees_pii` | `app/sql/` |
| Prompt injection via documents | Escaped `<untrusted_content>` wrappers, notice, flags in output, audit and metrics; agent system prompt treats results as data | `injection.py`, `client/agent.py` |
| Abuse / runaway agents | Per-client token bucket; agent step limit; schema validation before execution | `ratelimit.py`, `middleware.py`, `agent.py` |
| Secrets in logs | Redaction processor on all logs + audit events | `redaction.py` |
| Insecure prod config | Settings validation refuses `none`/`hs256` when `MCPKS_ENV=prod` | `config.py` |

## Results

Measured on a laptop (Windows 11, Python 3.13), last run before the initial commit:

| Check | Result |
|---|---|
| `pytest -q` | **124 passed** (3-12 s across runs) |
| `ruff check .` / `ruff format --check .` | clean |
| `mypy app client evals tests` (`disallow_untyped_defs`, `warn_return_any`, ...) | no issues in 40 source files |
| `python -m evals.run_eval` (18 questions, FakeLLM) | tool selection 1.0 · citation 1.0 · retrieval hit@3 1.0 · MRR 1.0 · tenant isolation 1.0 · injection flagged 1.0 · SQL success 1.0 |

Read the eval numbers for what they are: a small question set I wrote against my own sample
corpus, scored with a deterministic fake LLM. Perfect scores are expected; the value is as a
**regression gate** (a retrieval, scoping or tool-loop change that breaks a case fails CI).
With the FakeLLM, tool-selection and citation scores test the plumbing, not model judgement;
retrieval, tenant isolation, injection flagging and SQL execution are real measurements of the
server. `python -m evals.run_eval --llm claude` runs the same questions through Claude; I have
not published numbers from that mode.

## Project layout

```
app/
  server.py          MCP tools, resources, prompts, /healthz /readyz /metrics
  middleware.py      Guard middleware: principal, rate limit, audit, metrics (one choke point)
  services.py        Use-cases: scope checks, tenant scoping, validation, output formatting
  container.py       Composition root (dependency injection)
  config.py          pydantic-settings, MCPKS_ prefix, prod safety rails
  domain.py ports.py Domain model, errors and ports (hexagonal architecture)
  knowledge/         Markdown loader + chunker, embeddings, hybrid BM25 + vector index (RRF)
  sql/               SQL guard (sqlglot), read-only SQLite adapter, deterministic seed data
  security/          JWT verifier, token bucket, redaction, injection hygiene, audit sinks
client/              Reference agent: manual Claude tool-use loop over MCP; Claude + fake LLMs
evals/               Question set + eval runner (CI gate)
tests/               Unit, protocol end-to-end, HTTP auth and agent tests
data/kb/<tenant>/    Sample knowledge base (one directory per tenant)
deploy/              Kubernetes (Deployment, Service, HPA, PDB, NetworkPolicy), Prometheus config
docs/                Architecture, ADRs, interview guide
```

## Design decisions

* **Official SDK, thin adapters.** Transport, OAuth plumbing (protected-resource metadata,
  `WWW-Authenticate` challenges, scope checks) and schema generation come from the `mcp` SDK;
  this repo adds the verifier, policy and data layers. See [ADR 0001](docs/adr/0001-official-mcp-sdk-and-guard-middleware.md).
* **Parse, don't regex, SQL** - and never rely on one layer. See [ADR 0002](docs/adr/0002-defence-in-depth-read-only-sql.md).
* **Resource-server-only auth, tenant in the token.** The server validates tokens; it does not
  issue them. See [ADR 0003](docs/adr/0003-auth-tenancy-and-rate-limiting.md).
* **Stateless HTTP.** No MCP session affinity, so the Deployment scales horizontally behind any
  load balancer.
* **Untrusted by default.** Everything a tool returns is data; it is delimited, escaped and
  flagged, never interpreted.

## Configuration

All settings are environment variables prefixed `MCPKS_` (see `app/config.py` and
`.env.example`). Key ones: `MCPKS_ENV`, `MCPKS_AUTH_MODE` (`jwks`/`hs256`/`none`),
`MCPKS_PUBLIC_URL`, `MCPKS_JWKS_URL`, `MCPKS_STDIO_TENANT`, `MCPKS_RATE_LIMIT_PER_MINUTE`,
`MCPKS_SQL_MAX_ROWS`, `MCPKS_SQL_TIMEOUT_MS`, `MCPKS_SQL_ALLOWED_TABLES`, `MCPKS_OTEL_ENABLED`.

## Built with

Python 3.12+ · official MCP Python SDK (`mcp` 2.x) · Anthropic Claude API (`claude-opus-5-5`) ·
PyJWT · sqlglot · SQLite · Starlette/uvicorn · structlog · Prometheus · OpenTelemetry · Docker ·
Kubernetes · GitHub Actions.

**Built with AI assistance (Claude).** I used Claude as a pair programmer for scaffolding,
tests and documentation; the design decisions, threat model and trade-offs are documented in
`docs/` and I can walk through any of them.

## Run in a dev container

Needs Docker Desktop and VS Code with the **Dev Containers** extension (or the `devcontainer` CLI).
Open the repo and choose **Reopen in Container**. It installs the dependencies, so the commands below work as-is:

```bash
pytest -q
```

Ports forwarded to your machine: 8000. The same setup is built and tested in CI (`.github/workflows/devcontainer.yml`).

## License

MIT - see [LICENSE](LICENSE).
