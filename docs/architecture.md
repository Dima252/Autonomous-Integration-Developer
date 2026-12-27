# System Architecture

This document describes the whole system: request routing, retrieval, code validation,
streaming, storage and models. The agent design is in
[agent-architecture.md](agent-architecture.md). The reasoning behind each major choice is
in [decisions.md](decisions.md).

## Product requirements

| # | Requirement | How it is met |
|---|---|---|
| R1 | Small talk is answered instantly, without starting expensive processes | Two-tier router (§2). Most chit-chat never reaches an LLM, and the rest goes to the cheapest model. |
| R2 | Uses the exact, correct API docs and never invents endpoints | Structured API catalog + evaluated RAG + a grounding contract (§3) |
| R3 | Generated code is checked and fixed automatically until it is robust | Deterministic validation + diagnose/fix loop (§4, and the agent doc) |
| R4 | The user sees every internal step in real time | Typed run events → Redis Streams → resumable SSE (§5) |

## Design principles

1. **A fixed workflow with LLM decision points.** Code defines the stages and the allowed
   transitions. LLMs make the judgment calls at specific decision points. The system is
   never a free-form agent conversation.
2. **Deterministic checks before LLM checks.** Compilers, type checkers, tests and schema
   matching run before any LLM critic.
3. **Each request pays only for the tier it needs.** "Hi" costs about $0 and returns in
   well under a second.
4. **Every claim is measurable.** An eval harness and ablation studies back each one.

## 1. Overview

```
┌────────── Next.js mission-control UI ───────────┐
│ chat · agent graph · timeline · code · checks   │
└──────┬──────────────────────────▲───────────────┘
  POST /chat                SSE /runs/{id}/events (resumable)
       ▼                          │
┌──────────────── FastAPI gateway ┴───────────────┐
│  Router: Tier 0 rules+embeddings → Tier 1 LLM   │
└───┬──────────────┬──────────────────┬───────────┘
 chit-chat     docs Q&A          integration task
 direct reply  light RAG (1 call) enqueue run ──► Redis (queue + Streams event log)
                                                    ▼
                      ┌──────── Worker: LangGraph run ────────┐
                      │ analyst → architect → researchers →   │
                      │ contract → tests → coder → validator  │
                      │ ⟲ diagnostician → … → reviewer →      │
                      │ packager → memory curator             │
                      └───┬──────────────┬────────────────────┘
                          ▼              ▼
          Postgres 17 + pgvector     Sandbox (Docker, no network)
          docs index, API catalog,   + Prism mock servers built
          checkpoints, chats, memory   from provider OpenAPI specs
```

Components:

| Component | Responsibility |
|---|---|
| **Web** (Next.js) | Chat with routes and citations; a run workspace with the live agent graph, timeline, code diffs between iterations, checks, sources, and the assumption and decision ledger (ADR 015) |
| **API gateway** (FastAPI) | Auth, routing, the cheap paths (chit-chat, docs Q&A), run creation, SSE |
| **Worker** (LangGraph) | Executes integration runs. A run outlives any single HTTP request. |
| **Postgres + pgvector** | Docs index, API catalog, LangGraph checkpoints, conversations, long-term memory |
| **Redis** | Job queue, per-run event streams, rate limits |
| **Sandbox** | Runs untrusted generated code with no network access, alongside Prism mock servers |

## 2. Smart routing (R1)

| Tier | Mechanism | Latency (p50) | Cost | Handles |
|---|---|---|---|---|
| 0 | Whole-message rules (greetings, thanks, farewells, acknowledgements) | < 1 ms | $0 | 11% of the golden set |
| 0 | Nearest neighbour against labeled example messages (`voyage-4`), thresholds tuned by leave-one-out | ~300 ms | $0 (free tokens) | Paraphrased small talk: another 16% |
| 1 | Haiku 5.5 classifier with structured output: `intent`, `confidence`, `systems[]` | ~1.3 s | ~$0.0001 | Everything else |

- **Rules match the whole message**, so "hi, build me a Stripe webhook" is never small
  talk. Acknowledgements ("ok", "yes", "👍") skip tier 0 when the assistant has just
  asked a question, because then they are answers.
- **Tier 0 only ever answers `chitchat`.** Its only possible error is swallowing a real
  request, so its thresholds are tuned for zero false positives.
- **The nearest-neighbour lookup and the classifier start together.** Messages that
  aren't small talk wait no longer than the classifier alone. When tier 0 answers first,
  the classifier finishes in the background as a shadow check: its cost is recorded, and
  disagreements are logged as an online measure of tier 0's precision.
- A heavy intent below 0.5 confidence becomes `clarify`. A `followup_edit` with no run to
  edit becomes a new `integration_task`.

On the 111-case golden set (`python -m aidev.router eval`), Haiku 5.5 routes every
message correctly, including typos, Spanish and German, and prompt-injection attempts.
Tier 0 cuts the routing time for small talk from ~1.3 s to ~0.3 s. The numbers are in
ADR 012.

Intents and their routes:

| Intent | Route |
|---|---|
| `chitchat` | Rule hits get a template reply ($0, instant). Anything else gets a short streamed reply from the small model. |
| `docs_question` | One search (vector + rerank) and one streamed small-model answer that cites the excerpts as [n]. No graph, no worker. The router rewrites follow-ups ("what about pull requests?") into a standalone search query in the same call. |
| `integration_task` | Create a run and enqueue it. In Phase 2 the run is recorded and its event stream is live, but nothing executes it yet. |
| `followup_edit` | **Resume the existing run from its checkpoint** with a modified spec. Only the affected stages re-run. |
| `clarify` | Ask the user. If confidence is low, a question is cheaper than a wrong heavy run. |

## 3. Retrieval (R2)

API docs are semi-structured, and plain vector search over text chunks is how agents end
up inventing endpoints. Retrieval therefore has two surfaces.

### 3.1 Structured API catalog: exact lookups
Each provider's OpenAPI spec (Stripe, Slack, GitHub, HubSpot) is parsed into tables:
- `api_operations`: method, path, op_id, params, request/response schemas, scopes, plus
  a path regex for matching concrete requests back to an operation
- `api_webhook_events`: event name, payload schema
- `api_schemas`: named schemas. Operations refer to them by `$ref` and callers expand
  references to the depth they need (ADR 010).

The catalog is the **source of truth**. Generated code may only call operations that
exist here (see the contract in the agent doc).

| Provider | Spec | Operations | Webhook events |
|---|---|---|---|
| Stripe | OpenAPI 3.0 | 612 | 268, from the `enabled_events` enum, typed via `x-resourceId` |
| GitHub | OpenAPI 3.0 + `x-webhooks` | 1,242 | 275, full payload schemas |
| Slack | Swagger 2.0 (archived 2021) | 174 | none in the spec; covered by the docs index |
| HubSpot | 8 curated files out of ~700 | 82 | 48 names; payloads only in prose docs |

Sources are pinned to commit SHAs and ingestion is keyed by content hash, so re-running
`python -m aidev.catalog ingest` is a no-op until a pin changes. Provider quirks live in
small *profiles* (`catalog/profiles.py`), so the parser stays provider-agnostic.

### 3.2 Hybrid semantic index: fuzzy discovery
- **Documents** (`doc_chunks`, one row per chunk):
  - One compact chunk per catalog operation, webhook event and resource schema, rendered
    from the catalog so fuzzy questions find exact entries.
  - 57 curated provider guide pages (webhooks, signatures, auth, errors, rate limits,
    pagination), fetched as Markdown from the providers' `llms.txt` endpoints.
  - Guide pages are split along their headings into chunks of ~500–800 tokens, each
    with a breadcrumb (`Slack › chat.postMessage method › Arguments`). SDK samples in
    languages other than Python are dropped.
- **Indexing in two phases:** chunks are written first (full-text search works
  immediately), then embedded in resumable batches. Unchanged documents are skipped and
  identical chunk text reuses its vector, keyed by content hash.
- **Search** (chosen by the eval, ADR 011):
  - **Default:** pgvector HNSW cosine search for the top 50, then the **Voyage
    reranker** returns the top 8. About 0.8 s per search, most of it two API calls.
  - **Fallback:** BM25 computed in SQL over the Postgres `tsvector` (IDF from the GIN
    index, breadcrumb matches boosted). It needs no external service, so search
    degrades instead of failing when Voyage is unreachable.
  - **Hybrid** (BM25 + vectors fused with Reciprocal Rank Fusion) remains available
    as a mode for comparison.
  - Metadata filters: `provider`, `doc_type`.
- **Embeddings:** Voyage AI (`voyage-4`, 1024 dimensions) and `rerank-3`, behind
  `Embedder` / `Reranker` interfaces so a local model can be swapped in. The client
  paces itself to the account's rate limits and retries `429`s.
- **Evaluation:** a 66-query golden set (natural-language questions plus exact
  identifiers) with Hit@8, Recall@8 and MRR per configuration
  (`python -m aidev.rag eval`). Results are in ADR 011.
- **Planned: contextual retrieval.** A small model writes 1–2 sentences situating each
  guide chunk, through the Batch API. It will be tried as an eval ablation once the
  golden set is harder (ADR 011), and kept only if it measurably helps.

### 3.3 Engineering playbook corpus
A curated set of integration best practices is indexed alongside the vendor docs:
- idempotency
- signature verification
- returning 2xx fast and processing asynchronously
- retries with backoff
- respecting rate limits
- secrets in environment variables
- timeouts
- structured logging

The Architect applies it unprompted and the Reviewer enforces it.

### 3.4 Agent retrieval tools
- `search_docs(query, provider, doc_type)`
- `get_operation(op_id)`
- `get_webhook_event(type)`
- `get_schema(name)`
- `fetch_live_doc(url)`: domain-allowlisted. Fetched pages are indexed on the fly.

### 3.5 Freshness and safety
- Ingestion is versioned by content hash, with scheduled re-ingest.
- Retrieved text is treated as **data, never as instructions**, which defends against
  prompt injection planted in third-party docs.

## 4. Validation pipeline (R3)

The checks run in the sandbox, cheapest and most decisive first:

| # | Check | Catches |
|---|---|---|
| 1 | `uv pip install` the generated requirements | Missing or invented packages |
| 2 | `ruff` + `pyright` with the real provider SDKs installed | Syntax and type errors, **SDK methods that don't exist** |
| 3 | Grounding check: AST-extract every HTTP call and match it to the catalog | Invented REST endpoints and params |
| 4 | `bandit`, and `gitleaks` for hardcoded secrets | Insecure code (TLS checks off, shell injection, no timeout), leaked keys |
| 5 | `pytest` against Prism mock servers, plus **signed** webhook payload replays | Behavioral bugs, broken signature verification, calls the provider's spec doesn't allow |
| 6 | LLM Reviewer (only once 1–5 pass) | Unmet requirements, playbook violations |

The sandbox's isolation, the install rules, the stages and the seeded-bug eval are in
ADR 019. The diagnose/fix loop that consumes these results is described in the agent doc.

## 5. Streaming (R4)

**Event shape:** one typed envelope for every event:

```json
{ "run_id": "…", "seq": 42, "ts": "2026-10-21T12:00:25Z", "type": "iteration.started",
  "node": "coder", "label": "Caught missing dependency `stripe`, rewriting…", "data": { } }
```

**Event types:**
- `run.created` / `run.started` / `run.completed` / `run.failed`
- `step.started` / `step.completed`
- `clarification.requested`
- `assumption.recorded`
- `retrieval.hits` (with citations)
- `decision.recorded`
- `thought.update` (the model's progress notes between tool calls)
- `code.delta`
- `check.result`
- `iteration.started`
- `lesson.learned`

**Pipeline:**
1. Graph nodes emit events through the run's context (`RunContext.emit`).
2. Each is appended to a Redis Stream per run (`XADD`). A per-run counter supplies
   `seq`. The stream is capped at 10,000 entries and expires 7 days after the run ends.
3. `GET /runs/{id}/events` serves them as SSE. Each event's `id` is its stream entry id,
   so a reconnect with `Last-Event-ID` resumes right after the last event seen. The
   response ends after `run.completed` or `run.failed`. Idle connections get keep-alive
   comments.

**Chat replies** stream on the `POST /chat` response itself, as typed SSE events:
`conversation`, `route`, `citations` (docs questions), `run` (tasks), `delta`, `error`
and `done` (with the reply's cost and latency). Requests are validated before the stream
starts, so a bad request still gets a real status code (404, 422, 429, 503). If the
client disconnects mid-answer, the partial reply is saved and marked interrupted
(ADR 014).

The payload of each event type is specified in [ui-events.md](ui-events.md), which
is what the web UI renders. Finished runs are saved to Postgres for a "replay this run"
view, and can be exported as an event-log file that the UI plays back offline
(ADR 017, 018). Step labels come from templates, so they cost nothing. Only diagnosis text is
model-written.

## 6. State and memory

| Scope | Storage | Contents |
|---|---|---|
| Run state | LangGraph `PostgresSaver`, run in threads (ADR 020) | Typed blackboard per thread. Resumable and inspectable, and you can rewind to earlier steps. |
| Conversation | Postgres `messages` | Full history plus a rolling summary for long threads |
| User preferences | Postgres | Language, framework, style |
| Solution memory | pgvector | Successful runs (task embedding → contract + code), used as examples |
| Lessons / fix memory | pgvector | Lessons per provider; error fingerprint → successful patch |
| Events | Redis Streams | Replayable run event log |

## 7. Models and cost

All LLM calls go through a provider-agnostic `LLMClient`. Each role selects its model in
config, so switching is one line.

| Role | Development | Final evals / demo |
|---|---|---|
| Router, chit-chat, ingest enrichment, packager, memory curator | `claude-haiku-5-5` | `claude-haiku-5-5` |
| Analyst, architect, researcher, diagnostician, reviewer | `claude-haiku-5-5` | `claude-sonnet-5-5` (config flag) |
| Coder | `claude-haiku-5-5` | `claude-opus-5-5` |

Prices per million tokens (input / output):

| Model | Price |
|---|---|
| Haiku 5.5 | $0.10 / $0.50 |
| Sonnet 5.5 | $2 / $10 |
| Opus 5.5 | $4 / $20 |

Expected cost per heavy run:
- **Development (Haiku everywhere):** ~$0.04
- **Final configuration:** ~$1 before caching

Expected project total: **under $15**. Voyage embeddings and reranking fall within the
free token allowance.

**Spend caps (ADR 013).** Every paid call goes through a meter that checks a hard
monthly cap before the call and writes its cost to a `usage_ledger` table afterwards:
`ANTHROPIC_MONTHLY_USD_CAP` (default $5) and `VOYAGE_MONTHLY_TOKEN_CAP` (default 30M
tokens, the unit of Voyage's free allowance). Over the cap, LLM calls fail fast and docs
search falls back to BM25. `python -m aidev.llm usage` shows month-to-date spend.

**Cost levers:**
- **Prompt caching:** in the fix loop, the system prompt, contract and current files form a
  stable cached prefix, and each iteration only appends the new error report.
- **Batch API:** used for ingestion.
- **Per-role effort settings.**

**Claude API notes:**
- Set `effort` explicitly. Opus 5.5 defaults to `medium`.
- Forced `tool_choice` is rejected on Opus 5.5. Use `strict` tools with `auto`, or
  structured outputs.

## 8. Security

- **Generated code** runs only in the sandbox: no network except the mock servers, no host
  mounts, CPU/memory/time limits.
- **No real credentials** ever enter the sandbox. Tests use mock servers and fake signing
  secrets.
- **Retrieved docs and user input** are data. Tool outputs are never executed as
  instructions.
- **`fetch_live_doc`** is restricted to an allowlist of official documentation domains.

## 9. Observability and evaluation

- **Tracing:** Langfuse (self-hosted) + OpenTelemetry. Every LLM call, tool call and node
  transition is traced with its cost.
- **Golden set:** ~30 integration tasks across 4 providers, run in CI.
- **System metrics:**
  - task success rate
  - iterations to green
  - hallucinated-endpoint rate **with and without RAG** (ablation)
  - retrieval recall@8
  - router accuracy and the share of traffic served without the heavy path
  - chit-chat time-to-first-token
  - cost per task
- **Agent metrics:** see the agent doc, §7.

## 10. Tech stack

| Layer | Choice |
|---|---|
| Backend | Python 3.12, FastAPI, Pydantic v2, uv |
| Orchestration | LangGraph + Postgres checkpointer |
| LLMs | Anthropic SDK behind `LLMClient` |
| Retrieval | Postgres 17 + pgvector, Postgres full-text search, Voyage embeddings + reranker |
| Queue | Postgres (`FOR UPDATE SKIP LOCKED`, leases; ADR 020) |
| Events | Redis 7 Streams |
| Sandbox | Docker (`--network none`), Stoplight Prism |
| Frontend | Next.js (App Router), TypeScript, Tailwind, React Flow, Monaco, Motion |
| Observability | Langfuse, OpenTelemetry |
| CI | GitHub Actions |

## 11. Scope of v1

- **Providers:** Stripe, Slack, GitHub, HubSpot.
- **Generated code:** Python (FastAPI services, webhook handlers, API clients).
- **Sandbox:** local Docker.
- **Hosting:** nothing is always on. The README shows the scripted sample run until
  Phase 5 records real ones, and live mode runs
  the full stack on one VM created on demand (ADR 016, 018, and the README's Deployment
  section).
