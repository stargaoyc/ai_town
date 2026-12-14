# AI Town — Living Multi-Agent Virtual Town & Companion Engine

<p align="center">
  <strong><a href="README.md">简体中文</a></strong> · <strong>English</strong>
</p>

> A persistent, LLM-driven multi-agent virtual town where autonomous AI characters live, remember, reflect, plan, socialize, and build long-term companionship with you over Web and QQ (OneBot v11/v12).

**Core Philosophy**: *Not on-demand chatbots, but inhabitants with lives of their own.* Every reply is grounded in what the character actually experienced in town—even while you were away.

---

## Architecture Highlights

AI Town uses a four-plane modular architecture designed for both single-container local runs and horizontally scaled production deployments (see [RFC-0001](docs/rfc/0001-event-driven-actor-architecture.md) and [RFC-0002](docs/rfc/0002-architecture-closure-and-flagship-polish.md)):

```text
                        Web (React 19)  /  QQ (OneBot v11/v12)
                                         │
                                    Nginx Proxy
                                         │
              ┌──────────────────────────┴──────────────────────────┐
              ▼                                                     ▼
   API & Gateway Plane (Stateless N replicas)         Simulation & Worker Plane (Sharded)
   - FastAPI + WebSocket Token Streaming + SSE        - WorldEngine (Virtual Clock & Evolutions)
   - Interactive 2D Town Map API (/api/v1/town/map)   - Virtual Actor Mailboxes (blake2b sharding)
   - JWT + Redis-Shared SHA-256 API Key RBAC          - Pre-Perception Gate + System 1 / System 2
   - DomainEventSubscriber (Pub/Sub fan-out)          - OutboxRelay + EmbeddingWorker + Retention
              │                                                     │
              └──────────────────────────┬──────────────────────────┘
                                         ▼
          PostgreSQL 18 + pgvector (Single Source of Truth + Outbox)  +  Redis 8 (Hot Cache / Bus / Lua Atomic Control)
```

### Key Capabilities

| Capability | Design |
|------------|--------|
| **Virtual Actor + Dual-Process Cognition** | Per-character bounded FIFO actor mailbox (`ActorSupervisor`) with consistent-hash sharding; lightweight pre-perception + virtual-clock action duration guard + deterministic **System 1** fast path (zero embedding, zero LLM) + **System 2** ReAct planning. |
| **Native `AsyncOpenAI` Unified Gateway** | Zero LangChain runtime dependency. Persistent HTTP keep-alive connection pools, multi-source cooldown fallback, recursive Pydantic structured-output validation, Prefix-Cache-friendly prompt layering, capability-isolated Lua circuit breakers (`chat`/`embed`/`media`), and UTC-midnight-safe atomic budget reservations. |
| **Token-Level Streaming Chat** | Real-time streaming over both WebSocket (`/ws/chat/{id}` with `reply_start` / `reply_delta` / `reply` frames) and HTTP SSE (`POST /api/v1/messages/send/stream`), extracting clean reply text incrementally from structured JSON output. |
| **Interactive 2D Town Map** | Live SVG 2D town canvas (`/map`) with day/night & weather ambience, 12 interconnected scenes, travel-time road overlays, live character avatars/moods/actions, search highlighting, and quick admin dispatch. |
| **Hybrid Memory & Group Dynamics** | PostgreSQL 18 HASH-partitioned `memory_episodes` with `halfvec` HNSW + Reciprocal Rank Fusion (RRF) lexical reranking, two-tier reflection, daily/weekly/monthly/yearly diaries, O(1) Redis-indexed inter-character conversations, gossip propagation, two-way gifting, and market-linked shop pricing. |
| **Zero-Key Demo Mode** | Set `LLM_MOCK_ENABLED=true` to launch the complete town loop, streaming chat, and 2D map locally without any upstream LLM or embedding API key. |
| **Production Observability** | OpenTelemetry tail-sampling, Langfuse LLM tracing, Prometheus scraping for both `api` and `worker` (`:8001/metrics`), cross-instance aggregated Alertmanager rules, Grafana dashboards, Loki log rotation, and an offline architecture benchmark (`scripts/eval_architecture.py`). |

---

## Quick Start

### Prerequisites
- **Docker & Docker Compose** (recommended), or **Python 3.13+ (`uv`)**, **Node.js 22+ (`pnpm 11+`)**, **PostgreSQL 18+ (`pgvector`)**, **Redis 8.0+**

### 1. Docker Compose (All-in-One)

```bash
cp .env.example .env
# Fill in required secrets in .env:
#   POSTGRES_PASSWORD, REDIS_PASSWORD, JWT_SECRET
# Optional: set LLM_MOCK_ENABLED=true for zero-key local demo,
#           or set OPENAI_API_KEY / OPENAI_BASE_URL / EMBEDDING_MODEL_*
docker compose up -d
```

- **Web Dashboard & 2D Map**: `http://localhost:80`
- **Backend OpenAPI Docs**: `http://localhost:8001/docs`

### 2. Split API + Sharded Worker Deployment

```bash
# In .env: set RUN_BACKGROUND_WORKERS=false
docker compose --profile worker up -d
```

### 3. Full Observability Stack

```bash
docker compose --profile observability up -d
# Grafana: http://localhost:3000 | Jaeger: http://localhost:16686 | Langfuse: http://localhost:3001
```

### 4. Local Development & Offline Benchmark

```bash
# Backend
cd packages/backend
uv sync
uv run python scripts/eval_architecture.py   # Offline 24-character x 1-virtual-day benchmark
uv run ruff check src/ tests/ scripts/
uv run mypy src/ tests/
uv run pytest -q

# Frontend
cd ../frontend
pnpm install
pnpm run lint && pnpm run typecheck && pnpm test -- --run
```

---

## Documentation

- [Architecture Overview (ZH)](docs/architecture.md)
- [RFC-0001: Event-Driven Virtual Actor Architecture](docs/rfc/0001-event-driven-actor-architecture.md)
- [RFC-0002: Architecture Closure & Flagship Polish](docs/rfc/0002-architecture-closure-and-flagship-polish.md)
- [Deployment & Operations Guide](docs/deployment.md)
- [Configuration Reference](docs/config-reference.md)
- [Contributing Guide](CONTRIBUTING.md)
- [Security Policy](SECURITY.md)
