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

## Contents

- [The problem](#the-problem)
- [The solution](#the-solution)
- [Highlights](#highlights)
- [Architecture](#architecture)
- [High-level design](#high-level-design)
- [Low-level design](#low-level-design)
- [Design decisions](#design-decisions)
- [Quick start](#quick-start)
- [Connect it to Claude](#connect-it-to-claude)
- [Security model in one table](#security-model-in-one-table)
- [Results](#results)
- [Project layout](#project-layout)
- [Configuration](#configuration)
- [Built with](#built-with)
- [Run in a dev container](#run-in-a-dev-container)
- [Known limits](#known-limits)
- [Glossary](#glossary)
- [License](#license)

## The problem

AI apps are useful at work only when they can reach company data. The Model Context Protocol (MCP) makes the connection easy, but most examples stop there and skip the risky part:

- Who is calling, and which company's data may they see?
- What stops a model from running `DROP TABLE`, or reading a table it should not?
- What if a document contains hidden instructions for the model?
- Afterwards, can you prove who asked for what?

Giving a model a database password answers none of these.

## The solution

An MCP server that treats the model as an untrusted caller.

- **Four read-only tools:** search documents, read a document, run a SQL query, list tables.
- **One guard for every call:** identity, call limit and audit line, applied before any tool runs.
- **Three separate layers for SQL:** a parser with an allowlist, a database file opened read-only, and SQLite's own authorizer.
- **The company comes from the signed token,** never from the model's arguments.
- **No upload tool for the model.** People with the `kb:write` right add documents through a separate address, so a tricked model cannot plant one.

## Highlights

| Area | What's implemented |
|---|---|
| **MCP surface** | Tools `search_docs`, `get_document`, `run_sql`, `describe_schema`; resources `kb://index` and `kb://docs/{doc_id}`; prompts `answer_with_citations`, `sql_analyst`. Built on the official Python SDK (`mcp` 2.x `MCPServer`) |
| **Documents** | PDF, Word, Excel, PowerPoint, HTML, CSV, JSON, Markdown and text. Upload, replace, list and delete over HTTP or with `mcpks-docs`, or change the folder: a running server notices. Citations name the page, sheet, slide or section |
| **Search** | Keyword + embedding search with an optional reranker. Embeddings: offline hashing, a small local model, or Voyage |
| **Transports** | stdio (local, e.g. Claude Desktop) and Streamable HTTP (stateless + JSON responses, so any replica serves any request) |
| **AuthN / AuthZ** | OAuth 2.1 resource-server model from the MCP spec: JWT bearer tokens verified via JWKS (RS256/ES256) or a dev-only HS256 key; `iss`/`aud`/`exp` checks, audience bound to this server (RFC 8707), RFC 9728 protected-resource metadata, per-tool scopes (`kb:read`, `sql:read`) |
| **Tenant isolation** | Tenant comes from the token, never from tool arguments. Separate search index per tenant, separate SQLite file per tenant, "not found" responses that don't reveal other tenants' ids |
| **SQL safety** | Three independent layers: sqlglot AST allowlist (one SELECT, no writes anywhere incl. CTEs, no PRAGMA/ATTACH, table allowlist, no dangerous functions), `mode=ro` + `query_only` connection, SQLite authorizer callback. Plus statement timeout and row cap |
| **Abuse controls** | Per-client token-bucket rate limit, input validation in the JSON schema *and* the service layer, bounded metric cardinality |
| **Audit** | One structured JSON event per tool call / resource read - who, what, outcome, latency, which documents were exposed - including rejected, unknown-tool and malformed calls |
| **Injection hygiene** | Tool output wrapped in escaped `<untrusted_content>` elements with provenance, a fixed "data, not instructions" notice, and heuristic flagging (logged, metered, never silently dropped) |
| **Secrets** | Redaction processor on every log line and audit event (bearer tokens, JWTs, API keys, private keys, `password=`...); prod refuses dev auth modes at startup |
| **Observability** | structlog JSON logs (stderr, so stdio stays clean), Prometheus metrics, OpenTelemetry spans (the SDK emits them; `MCPKS_OTEL_ENABLED` ships them over OTLP) |
| **Quality** | 161 tests (SQL-guard bypass corpus, auth, rate limiting, in-process MCP end-to-end, real HTTP auth stack, agent loop) and an eval gate that runs without an API key |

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

## High-level design

### Main parts

| Part | What it is responsible for | Code |
|---|---|---|
| **AI app** | Any program that speaks MCP. |  |
| **Example agent** | Shows how Claude uses the tools. | [`McpAgent`](client/agent.py) |
| **Editor** | Uploads documents with a special pass. |  |
| **Document upload** | Adds, lists and deletes files, outside the AI tools. | [`add_document_routes`](app/document_routes.py) |
| **Document library** | Reads changed files and swaps them in. | [`DocumentLibrary`](app/knowledge/library.py) |
| **Guard** | Finds the caller, applies limits and logs. | [`GuardMiddleware`](app/middleware.py) |
| **Token check** | Checks the signed pass of the caller. | [`JwtTokenVerifier`](app/security/auth.py) |
| **MCP server** | Offers search, read, SQL and table list. | [`build_mcp_server`](app/server.py) |
| **Knowledge service** | Checks rights and builds the answer. | [`KnowledgeService`](app/services.py) |
| **Document search** | Finds passages by keyword and meaning. | [`MemoryKnowledgeIndex`](app/knowledge/search.py) |
| **SQL guard** | Allows one simple read from known tables. | [`SqlGuard`](app/sql/guard.py) |
| **Database** | One file per company. | [`SqliteBackend`](app/sql/sqlite.py) |
| **Audit log** | Who, what and result, with secrets removed. | [`JsonLinesAuditSink`](app/security/audit.py) |

### Layers

| Layer | Purpose | Where |
|---|---|---|
| Entry points | Start-up, tools, uploads and commands | [`main.py`](app/main.py) [`server.py`](app/server.py) [`document_routes.py`](app/document_routes.py) [`docs_cli.py`](app/docs_cli.py) [`devtoken.py`](app/devtoken.py) |
| Safety | Identity, limits, log and hiding secrets | [`app/middleware.py`](app/middleware.py), [`app/security`](app/security) |
| Use cases | What each tool does | [`app/services.py`](app/services.py) |
| Documents | Reading files, following changes and searching | [`app/knowledge`](app/knowledge) |
| Database | Checking and running SQL | [`app/sql`](app/sql) |
| Example client | A small agent | [`client`](client) |
| Shared basics | Data shapes, settings and wiring | [`domain.py`](app/domain.py) [`ports.py`](app/ports.py) [`config.py`](app/config.py) [`container.py`](app/container.py) [`observability.py`](app/observability.py) |
| Evaluation | Checks answers and safety | [`evals`](evals) |

## Low-level design

### Step by step: a document search

1. The AI app sends a call with its pass. [`JwtTokenVerifier.verify_token`](app/security/auth.py)
2. The guard finds the caller and checks the call limit. [`GuardMiddleware`](app/middleware.py)
3. The search tool hands over to the service. [`build_mcp_server.search_docs`](app/server.py)
4. The service checks the caller has the right to read documents. [`require_scope`](app/services.py)
5. Only this company's index is searched. [`MemoryKnowledgeIndex.search`](app/knowledge/search.py)
6. Text is marked as "information, not instructions". [`wrap_untrusted`](app/security/injection.py)
7. One line is written to the log. [`prepare_event`](app/security/audit.py)

### Step by step: adding a document

1. A file is sent with a pass that has the write right. [`add_document_routes`](app/document_routes.py)
2. The file name must be plain and of a known type. [`check_filename`](app/knowledge/library.py)
3. The text is read and split at headings. [`chunk_document`](app/knowledge/loader.py)
4. Each passage is turned into numbers. [`MemoryKnowledgeIndex.prepare`](app/knowledge/search.py)
5. The file is saved, and the search index is swapped in one step. [`DocumentLibrary.put`](app/knowledge/library.py)
6. Other copies of the server find the change in the shared folder. [`Container.watch`](app/container.py)

### Step by step: a database question

1. The AI app sends a query. [`build_mcp_server.run_sql`](app/server.py)
2. The query is read and must be a single read. [`SqlGuard.check`](app/sql/guard.py)
3. Only tables on the allowed list pass. [`SqlGuard.allowed_tables`](app/sql/guard.py)
4. It runs on a file opened as read-only. [`SqliteBackend.execute`](app/sql/sqlite.py)
5. The database itself refuses anything else. [`SqliteBackend._authorizer`](app/sql/sqlite.py)

### Who may do what

| Right (scope) | Allows |
|---|---|
| `kb:read` | Search and read documents |
| `sql:read` | List tables and run queries |
| `kb:write` | Add, replace and delete documents over HTTP, outside the model's tools |

A `Principal` (`tenant`, `client_id`, `subject`, `scopes`, `transport`) is built from the verified token for HTTP, or from local settings for stdio.

### One tool call

```mermaid
sequenceDiagram
    participant C as AI app
    participant G as Guard
    participant T as Tool
    participant A as Audit log
    C->>G: tools/call + token
    G->>G: who is calling?
    G->>G: under the call limit?
    G->>T: run with this principal
    T->>T: check the scope
    T-->>G: result, marked as untrusted text
    G->>A: who, what, result, time (secrets removed)
    G-->>C: result
```

The guard covers `tools/call` and `resources/read`. A new tool gets the same checks without any extra code.

### SQL checks, in order

1. **Parser (`SqlGuard`)**: at most 4,000 characters, exactly one statement, and it must be a `SELECT`. Tables must be on the allowlist. Schema prefixes other than `main`, table functions and dangerous functions are refused. Comments are dropped.
2. **Connection**: the file is opened read-only.
3. **SQLite authorizer**: called by the database for every read and function, and refuses anything else.
4. **Limits**: 200 rows and 2 seconds.

### Documents and search

- Text is split at headings, up to 1,200 characters per passage.
- Each tenant has its own in-memory index with keyword and vector search.
- New content is prepared completely, then swapped in. A broken file leaves the old version working.
- The folder on disk is the source of truth. Each server copy looks for changes every 30 seconds.

### Limits

| Setting | Default |
|---|---|
| Calls per minute / burst | 60 / 20 |
| Upload size | 25 MB |
| Passages per document | 2,000 |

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

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest -q                     # 161 tests, ~20 s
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

### Add your own documents

Documents live in `data/kb/<tenant>/`. Each file is one document; replacing it replaces the
document. There are three ways to change them, and none needs a restart:

```bash
# 1. Over HTTP, with a token that has the separate kb:write scope
TOKEN=$(mcpks-devtoken --tenant acme --scopes "kb:read kb:write")
curl -T handbook.pdf -H "Authorization: Bearer $TOKEN" localhost:8000/v1/documents/handbook.pdf
curl -H "Authorization: Bearer $TOKEN" localhost:8000/v1/documents
curl -X DELETE -H "Authorization: Bearer $TOKEN" localhost:8000/v1/documents/handbook-pdf

# 2. From the command line, without a server
mcpks-docs --tenant acme add handbook.pdf policies/*.docx

# 3. Copy or sync files into the folder; the server looks every MCPKS_KB_REFRESH_SECONDS (30)
```

An upload is read and embedded before anything is replaced, so a damaged file or a failing
embedding service leaves the old version in place. The list shows files that could not be read.

**The AI client can't upload or delete.** The MCP tools stay read-only, and `kb:write` is not
advertised to MCP clients: a model that reads untrusted text should not also be able to plant it.

### Docker

```bash
docker compose up --build     # server + Jaeger (http://localhost:16686) + Prometheus (http://localhost:9090)
```

The image (`ghcr.io/saketodin/mcp-knowledge-server`) is multi-stage, runs as a non-root user and
works with a read-only root filesystem; the sample databases are baked in at build time. Compose
keeps the documents in a volume and turns on the local embedding and reranking models, which are
downloaded on first start (`MCPKS_EMBEDDING_PROVIDER=hashing MCPKS_RERANKER=none` to skip that).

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
| Injected model plants or deletes documents | No write tools; HTTP routes need `kb:write`, are audited and flag suspicious uploads | `document_routes.py` |
| Dangerous uploads | Plain file names only, size, unpacked-size and passage limits, atomic replace, tenant from the token | `library.py`, `parsers.py` |
| Abuse / runaway agents | Per-client token bucket; agent step limit; schema validation before execution | `ratelimit.py`, `middleware.py`, `agent.py` |
| Secrets in logs | Redaction processor on all logs + audit events | `redaction.py` |
| Insecure prod config | Settings validation refuses `none`/`hs256` when `MCPKS_ENV=prod` | `config.py` |

## Results

Measured on a laptop (Windows 11, Python 3.13):

| Check | Result |
|---|---|
| `pytest -q` | **161 passed** (6-18 s across runs) |
| `ruff check .` / `ruff format --check .` | clean |
| `mypy app client evals tests` (`disallow_untyped_defs`, `warn_return_any`, ...) | no issues in 47 source files |
| `python -m evals.run_eval` (18 questions, FakeLLM) | tool selection 1.0 · citation 1.0 · retrieval hit@3 1.0 · MRR 1.0 · tenant isolation 1.0 · injection flagged 1.0 · SQL success 1.0 |

Read the eval numbers for what they are: a small question set I wrote against my own sample
corpus, scored with a deterministic fake LLM. Perfect scores are expected; the value is as a
**regression gate** (a retrieval, scoping or tool-loop change that breaks a case fails CI).
With the FakeLLM, tool-selection and citation scores test the plumbing, not model judgement;
retrieval, tenant isolation, injection flagging and SQL execution are real measurements of the
server. `python -m evals.run_eval --llm claude` runs the same questions through Claude; I have
not published numbers from that mode.

### Search on reworded questions

The questions above share words with the documents. `python -m evals.search_eval --compare` asks 20
questions that mostly don't ("How many vacation days do I get?" for "paid annual leave"):

| Embeddings | Reranker | Right passage first | In the top 3 | MRR@5 |
|---|---|---|---|---|
| hashing (default) | none | 20% | 40% | 0.33 |
| hashing | local | 45% | 75% | 0.59 |
| fastembed | none | 45% | 75% | 0.60 |
| fastembed (compose) | local (compose) | 55% | 80% | 0.68 |

So use real embeddings for real users: `pip install -e ".[embeddings]"`, then
`MCPKS_EMBEDDING_PROVIDER=fastembed MCPKS_RERANKER=local`. The models are small, run on the CPU,
need no key and send no text anywhere. The offline default exists for tests and CI. Voyage is
supported but was not measured (it needs a key). Twenty questions show a direction, not a precise score.

## Project layout

```
app/
  server.py          MCP tools, resources, prompts, /healthz /readyz /metrics
  middleware.py      Guard middleware: principal, rate limit, audit, metrics (one choke point)
  services.py        Use-cases: scope checks, tenant scoping, validation, output formatting
  container.py       Composition root (dependency injection)
  config.py          pydantic-settings, MCPKS_ prefix, prod safety rails
  domain.py ports.py Domain model, errors and ports (hexagonal architecture)
  document_routes.py HTTP upload, list and delete (kb:write), outside MCP on purpose
  docs_cli.py        mcpks-docs: the same from the command line
  knowledge/         File parsers, chunker, folder sync, embeddings, reranker, hybrid index (RRF)
  sql/               SQL guard (sqlglot), read-only SQLite adapter, deterministic seed data
  security/          JWT verifier, token bucket, redaction, injection hygiene, audit sinks
client/              Reference agent: manual Claude tool-use loop over MCP; Claude + fake LLMs
evals/               Question set + eval runner (CI gate)
tests/               Unit, protocol end-to-end, HTTP auth and agent tests
data/kb/<tenant>/    Sample knowledge base (one directory per tenant)
deploy/              Kubernetes (Deployment, Service, HPA, PDB, NetworkPolicy), Prometheus config
docs/                Architecture, ADRs, interview guide
```

## Configuration

All settings are environment variables prefixed `MCPKS_` (see `app/config.py` and
`.env.example`). Key ones: `MCPKS_ENV`, `MCPKS_AUTH_MODE` (`jwks`/`hs256`/`none`),
`MCPKS_PUBLIC_URL`, `MCPKS_JWKS_URL`, `MCPKS_STDIO_TENANT`, `MCPKS_RATE_LIMIT_PER_MINUTE`,
`MCPKS_SQL_MAX_ROWS`, `MCPKS_SQL_TIMEOUT_MS`, `MCPKS_SQL_ALLOWED_TABLES`, `MCPKS_OTEL_ENABLED`, `MCPKS_KB_REFRESH_SECONDS`,
`MCPKS_MAX_UPLOAD_MB`, `MCPKS_MAX_CHUNKS_PER_DOCUMENT`, `MCPKS_EMBEDDING_PROVIDER`, `MCPKS_RERANKER`,
`MCPKS_EMBEDDING_CACHE` (keeps vectors on disk so a restart does not embed, or pay, again).

<details>
<summary>All 48 settings with their defaults</summary>

From [`app/config.py`](app/config.py):

| Environment variable | Default | Notes |
|---|---|---|
| `MCPKS_ENV` | `dev` |  |
| `MCPKS_SERVICE_NAME` | `mcp-knowledge-server` |  |
| `MCPKS_VERSION` | `0.2.0` |  |
| `MCPKS_DATA_DIR` | `data` |  |
| `MCPKS_TENANTS` | `acme,globex` |  |
| `MCPKS_KB_REFRESH_SECONDS` | `30` |  |
| `MCPKS_MAX_UPLOAD_MB` | `25` |  |
| `MCPKS_MAX_CHUNKS_PER_DOCUMENT` | `2000` |  |
| `MCPKS_DOCUMENT_MAX_CHARS` | `40000` |  |
| `MCPKS_HOST` | `127.0.0.1` |  |
| `MCPKS_PORT` | `8000` |  |
| `MCPKS_PUBLIC_URL` | `http://localhost:8000/mcp` |  |
| `MCPKS_STATELESS_HTTP` | `True` | no sticky sessions needed -> any replica can serve any request |
| `MCPKS_JSON_RESPONSE` | `True` |  |
| `MCPKS_AUTH_MODE` | `hs256` |  |
| `MCPKS_JWT_ISSUER` | `https://auth.dev.local` |  |
| `MCPKS_JWT_AUDIENCE` | `None` | defaults to public_url |
| `MCPKS_JWKS_URL` | `None` |  |
| `MCPKS_JWT_ALGORITHMS` | `RS256,ES256` |  |
| `MCPKS_DEV_HS256_SECRET` | a built-in value for development only. Set your own |  |
| `MCPKS_TENANT_CLAIM` | `tenant` |  |
| `MCPKS_REQUIRED_SCOPES` | `kb:read` |  |
| `MCPKS_CLOCK_SKEW_SECONDS` | `30` |  |
| `MCPKS_STDIO_TENANT` | `acme` |  |
| `MCPKS_STDIO_SCOPES` | `kb:read sql:read` |  |
| `MCPKS_RATE_LIMIT_PER_MINUTE` | `60` |  |
| `MCPKS_RATE_LIMIT_BURST` | `20` |  |
| `MCPKS_MAX_QUERY_CHARS` | `500` |  |
| `MCPKS_SQL_MAX_ROWS` | `200` |  |
| `MCPKS_SQL_TIMEOUT_MS` | `2000` |  |
| `MCPKS_SQL_MAX_QUERY_CHARS` | `4000` |  |
| `MCPKS_SQL_ALLOWED_TABLES` | `customers,orders,products,support_tickets` |  |
| `MCPKS_SEARCH_DEFAULT_K` | `5` |  |
| `MCPKS_SEARCH_MAX_K` | `20` |  |
| `MCPKS_EMBEDDING_PROVIDER` | `hashing` |  |
| `MCPKS_EMBEDDING_MODEL` | `BAAI/bge-small-en-v1.5` | fastembed only |
| `MCPKS_EMBEDDING_CACHE` | `None` | SQLite file; saves embedding again after a restart |
| `MCPKS_RERANKER` | `none` |  |
| `MCPKS_RERANK_MODEL` | `Xenova/ms-marco-MiniLM-L-6-v2` |  |
| `MCPKS_RERANK_CANDIDATES` | `20` |  |
| `MCPKS_EMBEDDING_DIM` | `512` |  |
| `MCPKS_VOYAGE_API_KEY` | `None` |  |
| `MCPKS_VOYAGE_MODEL` | `voyage-3.5` |  |
| `MCPKS_RRF_K` | `60` |  |
| `MCPKS_LOG_JSON` | `False` |  |
| `MCPKS_AUDIT_LOG_PATH` | `None` | None -> structured JSON on stderr |
| `MCPKS_OTEL_ENABLED` | `False` |  |
| `MCPKS_OTEL_ENDPOINT` | `http://localhost:4317` |  |

</details>

## Built with

Python 3.12+ · official MCP Python SDK (`mcp` 2.x) · Anthropic Claude API (`claude-opus-5-5`) ·
PyJWT · sqlglot · SQLite · Starlette/uvicorn · structlog · Prometheus · OpenTelemetry · Docker ·
Kubernetes · GitHub Actions.

The design decisions, threat model and trade-offs are documented in `docs/`.

## Run in a dev container

Needs Docker Desktop and VS Code with the **Dev Containers** extension (or the `devcontainer` CLI).
Open the repo and choose **Reopen in Container**. It installs the dependencies, so the commands below work as-is:

```bash
pytest -q
```

Ports forwarded to your machine: 8000. The same setup is built and tested in CI (`.github/workflows/devcontainer.yml`).

## Known limits

- Marking text helps, but cannot fully stop a model from being tricked.
- Call limits are counted in each copy of the server.
- A replaced document is not kept. Use git or versioned storage if you need its history.
- Everyone in a company who may read documents can read all of them.
- Scanned pages have no text to read. The upload names the pages it skipped.
- Development passes are only for testing; real use needs a login service.

## Glossary

| Word | Meaning |
|---|---|
| **MCP** | Model Context Protocol, a standard way to give AI apps tools |
| **Bearer token** | A digital pass sent with each call |
| **Scope** | A right on the pass, such as "may read documents" |
| **Tenant** | One company using the server |
| **stdio** | A local connection between two programs |
| **Audit log** | A record of who did what |

## License

MIT - see [LICENSE](LICENSE).
