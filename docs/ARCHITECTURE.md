# Architecture

## 1. Problem

Teams want their AI assistants (Claude Desktop, Claude Code, internal agents) to answer
questions from company documents and analytics data. MCP makes the *connection* easy. The hard
part is making it **safe**: an LLM is an untrusted, easily-persuaded client acting on behalf of
a user, and the documents it reads may themselves contain hostile instructions.

### Requirements

| Functional | Non-functional |
|---|---|
| Search the knowledge base with citations | Tenant A can never read tenant B's documents or rows |
| Read a whole document (tool and `kb://` resource) | No write path to the database, by construction |
| Run read-only SQL; inspect the schema | Every tool call attributable and auditable |
| Work over stdio (local) and HTTP (remote) | Standards-based auth (MCP authorization spec / OAuth 2.1) |
| Reusable prompt templates | Bounded cost per caller (rate limits, timeouts, row caps) |
| | Horizontally scalable, observable, tested in CI without API keys |

## 2. Components (hexagonal)

```mermaid
flowchart TB
    subgraph Adapters_in["Driving adapters"]
      STDIO[stdio transport]
      HTTP[Streamable HTTP transport<br/>+ SDK bearer auth]
    end
    subgraph Core
      MW[GuardMiddleware]
      TOOLS[server.py<br/>tools · resources · prompts]
      SVC[KnowledgeService]
      GUARD[SqlGuard]
    end
    subgraph Ports
      P1[KnowledgeIndex]
      P2[SqlBackend]
      P3[RateLimiter]
      P4[AuditSink]
      P5[Embedder]
    end
    subgraph Adapters_out["Driven adapters"]
      A1[MemoryKnowledgeIndex]
      A2[SqliteBackend]
      A3[TokenBucketLimiter]
      A4[JsonLinesAuditSink / MemoryAuditSink]
      A5[Hashing / Fast / VoyageEmbedder]
    end
    STDIO --> MW
    HTTP --> MW
    MW --> TOOLS --> SVC
    SVC --> GUARD
    SVC --> P1 --> A1
    SVC --> P2 --> A2
    MW --> P3 --> A3
    MW --> P4 --> A4
    A1 --> P5 --> A5
```

`app/container.py` is the only module that picks concrete adapters. Tests swap in
`MemoryAuditSink` and custom limiters; production could swap in a Redis limiter, a
Postgres/pgvector index or a Postgres read replica without touching the core.

## 3. Request flow (HTTP tool call)

```mermaid
sequenceDiagram
    participant C as MCP client
    participant A as SDK auth middleware
    participant V as JwtTokenVerifier
    participant G as GuardMiddleware
    participant T as Tool (server.py)
    participant S as KnowledgeService
    participant D as SQL guard + SQLite
    C->>A: POST /mcp tools/call run_sql (Authorization: Bearer JWT)
    A->>V: verify_token(jwt)
    V-->>A: AccessToken(client_id, scopes, tenant claim) or None -> 401
    A->>A: required scope kb:read? else 403
    A->>G: JSON-RPC message (token in context var)
    G->>G: Principal from token; rate limit (tenant:client) -> isError if exceeded
    G->>T: call_next (principal in context var)
    T->>S: run_sql(principal, sql)
    S->>S: require sql:read
    S->>D: guard.check(sql) -> canonical SQL; execute(principal.tenant, ...)
    D-->>S: rows (<= max_rows, < timeout)
    S-->>T: ToolOutput(text wrapped in <untrusted_content>, structured data)
    T-->>G: CallToolResult
    G->>G: outcome, metrics, ONE audit event
    G-->>C: result
```

Over stdio the first two steps disappear: the principal is the single local identity from
`MCPKS_STDIO_TENANT`/`MCPKS_STDIO_SCOPES`.

## 4. Security design

### 4.1 Authorization (HTTP)

The server is an OAuth 2.1 **resource server** as described by the MCP authorization spec:

* It publishes RFC 9728 Protected Resource Metadata at
  `/.well-known/oauth-protected-resource/mcp` naming the authorization server and scopes, and
  returns `401` with a `WWW-Authenticate: Bearer resource_metadata=...` challenge, so
  spec-compliant clients can discover where to sign in. (SDK-provided.)
* `JwtTokenVerifier` checks signature (JWKS in prod, HS256 only in dev), algorithm allowlist,
  `iss`, `aud` == `MCPKS_PUBLIC_URL` (audience binding: a token issued for another API is
  useless here), `exp`/`nbf`/`iat`, `sub`, and that the tenant claim names a tenant this
  deployment serves. The SDK then re-checks the resource indicator (`validate_token_resource`).
* Scopes: `kb:read` is required at the transport (403 otherwise); `sql:read` is checked per tool
  in the service layer, so a docs-only client cannot run SQL.

The server does **not** issue tokens. Running an authorization server inside every MCP server
duplicates identity logic; delegating to the company IdP gives SSO, MFA, revocation and
offboarding for free. See ADR 0003.

### 4.2 Tenant isolation

Defence in depth, all keyed off `principal.tenant` (from the token):

1. No tool takes a tenant argument - there is nothing for a prompt-injected model to change.
2. The search index holds a separate structure per tenant; a query can only score that tenant's chunks.
3. Each tenant has its own SQLite file; the path is built from a regex-validated tenant id.
4. Not-found responses are identical for "exists in another tenant" and "does not exist".

Tested over the real HTTP stack in `tests/test_http_auth.py::test_tenant_comes_from_the_token`
and in the eval (`sec-cross-tenant`).

### 4.3 Read-only SQL

See ADR 0002. Three layers, each sufficient on its own for the common attacks:

| Layer | Blocks |
|---|---|
| `SqlGuard` (sqlglot AST) | stacked statements, any write/DDL node anywhere (incl. `WITH d AS (DELETE ... RETURNING *)`), PRAGMA, ATTACH, `SELECT INTO`, non-allowlisted / schema-qualified tables, table-valued functions, `load_extension`/`readfile`/`randomblob`/`sqlite_*`; executes the re-rendered canonical SQL (comments stripped) |
| Connection | `file:...?mode=ro` URI and `PRAGMA query_only=ON` |
| SQLite authorizer | denies every action except SELECT/READ/FUNCTION/RECURSIVE; READ only on allowlisted tables in `main`; same function blocklist |
| Limits | progress-handler timeout (kills runaway recursive CTEs / cartesian joins), `fetchmany(max_rows+1)` cap |

`tests/test_sqlite_backend.py` proves layers 2-3 hold with the guard bypassed.

### 4.4 Prompt-injection hygiene

The server cannot make a model immune, so it makes the trust boundary explicit and observable:
every retrieved passage, document and result table is wrapped in an `<untrusted_content>`
element with provenance attributes; the content is XML-escaped so it cannot close the wrapper;
a fixed notice precedes it; a heuristic flags likely injections (`injection_suspected="true"`),
which is counted in Prometheus and recorded in the audit event. Content is never dropped -
silently hiding data from the user is worse than flagging it. The reference agent's system
prompt tells the model to treat results as data and never to call a tool because a result said
so; the sample corpus contains a planted injection (`partner-integration-notes`) that the eval
checks.

### 4.5 Audit and redaction

`GuardMiddleware` runs as SDK server middleware *before* argument validation and tool lookup,
so every `tools/call` and `resources/read` produces exactly one event - including unknown
tools, schema-invalid arguments, rate-limited and denied calls. Events carry tenant, client,
subject, transport, method, target, redacted + size-capped arguments, outcome, latency, the
document ids exposed and row counts. All logs and audit events pass through the redaction
processor. Logs and audit go to stderr (or a file): stdout belongs to the stdio protocol.

## 5. Documents and retrieval

`data/kb/<tenant>/` is the source of truth. `DocumentLibrary` compares file times and sizes with
what is indexed, re-reads only what changed, and swaps the tenant's index in one step. It runs at
start, every `MCPKS_KB_REFRESH_SECONDS`, and before each upload or delete. An upload is parsed and
embedded first, then written to a temporary file and renamed. Replicas share the folder, not a
queue or database: simple, at the price of a short delay before other replicas see a change.

| What goes wrong | What happens |
|---|---|
| Damaged or half-copied file | The last good version keeps answering; the list reports the file |
| Embedding service down | Upload returns 503 and changes nothing; the folder scan retries |
| Volume not mounted | The index stays; it is not treated as "everything deleted" |
| Two files with the same id | The first is used, the other is reported; delete removes both |

A PDF page, sheet or slide becomes a heading, so every file type is chunked like markdown. Text is
split on headings (long sections between paragraphs, then lines, sentences, words), so each chunk has a
section anchor and a citable URI `kb://docs/<id>#<anchor>`. Search runs BM25 (exact terms,
codes like `PAY-5021`, light plural folding) and cosine similarity over embeddings, fused with
Reciprocal Rank Fusion (`sum 1/(k + rank)`, k=60) so the two score scales never need
normalising. The default embedder is a deterministic feature-hashing embedder (no network, so
CI is reproducible); `VoyageEmbedder` is the production option behind the same port.

## 6. Scaling and operations

* **Stateless HTTP** (`stateless_http=True`, JSON responses): no MCP session affinity; HPA scales
  on CPU; PDB keeps 2 replicas during node drains.
* **Per-replica state**: the index (built from the shared `data/kb` folder, kept up to date by scanning) and
  the rate-limit buckets. With N replicas the effective limit is up to N x the configured rate;
  ADR 0003 covers when to move buckets to Redis.
* **Image**: multi-stage, non-root, read-only root filesystem, sample DBs baked at build time.
* **Signals**: `mcpks_tool_calls_total{tool,outcome}`, `mcpks_tool_call_seconds`,
  `mcpks_rate_limited_total`, `mcpks_auth_failures_total{reason}`, `mcpks_sql_rejected_total`,
  `mcpks_injection_suspected_total`; SDK OpenTelemetry spans per MCP message, exported via OTLP
  when `MCPKS_OTEL_ENABLED=true`.
* `/healthz`, `/readyz`, `/metrics` are SDK custom routes and therefore **not** behind bearer
  auth; the NetworkPolicy restricts who can reach pods.

## 7. Failure modes

| Failure | Behaviour |
|---|---|
| IdP / JWKS unreachable | PyJWKClient caches keys (5 min); after that new tokens fail closed with 401, metric `auth_failures{reason="jwks"}` |
| Runaway query | Cancelled at `MCPKS_SQL_TIMEOUT_MS`, `timeout` outcome in audit |
| Client loops on a tool | Token bucket returns an `isError` result with retry-after; agent has a step cap |
| Malicious document | Delivered wrapped + flagged; never executed |
| Misconfigured prod (`auth_mode=none`/`hs256`) | Process refuses to start |
| Missing tenant DB | `not_found` tool error; other tenants unaffected |

## 8. Known limitations

* The index is in memory in every replica; fine for thousands of passages per tenant, not millions.
* A replaced document's old version is not kept. Keep the folder in git or on versioned storage if
  you need history.
* No OCR: scanned pages have no text. The upload names the pages that were skipped.
* After a restart, a file that is damaged on disk is missing until it is fixed (and reported).
* Rate limits are per replica (see ADR 0003).
* SQLite only; a Postgres adapter would use a read-only role, `default_transaction_read_only`,
  `statement_timeout` and row-level security instead of the SQLite authorizer.
* No document-level ACLs inside a tenant (all users of a tenant with `kb:read` see all its docs).
* The injection heuristic is a tripwire, not a classifier.
