# AI Town

<p align="center">
  <a href="README.md">简体中文</a> · <strong>English</strong> · <a href="docs/architecture.md">Architecture</a> · <a href="docs/api-spec.md">API Spec</a> · <a href="docs/deployment.md">Deployment</a>
</p>

An LLM-driven multi-agent virtual town and long-term companion engine. Autonomous characters follow daily schedules, accumulate persistent memories, reflect, plan, and socialize across 12 town locations while interacting with users over Web and QQ (OneBot v11/v12).

**Design Principle**: Character state and memory are persisted and mutated by application code, not fabricated inside a single prompt turn. Replies are grounded in recorded town events, memories, and relationships, and the simulation continues to advance while users are offline.

---

## Architecture Overview

AI Town uses a four-plane architecture designed for both single-container local runs and horizontally scaled production deployments (see [ADR-0004](docs/adr/0004-postgresql-as-source-of-truth.md) and the [RFC Index](docs/rfc/README.md)):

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
| **Native `AsyncOpenAI` Unified Gateway** | Zero LangChain runtime dependency. Persistent HTTP keep-alive connection pools, dual-tier model routing (`MODEL_CHAT` + optional low-cost `MODEL_UTILITY`), multi-source cooldown fallback, recursive Pydantic structured-output validation, Prefix-Cache-friendly prompt layering, capability-isolated Lua circuit breakers (`chat`/`embed`/`media`), and UTC-midnight-safe atomic budget reservations. |
| **Token-Level Streaming Chat & Pluggable TTS** | Real-time streaming over both WebSocket (`/ws/chat/{id}` with `reply_start` / `reply_delta` / `reply` frames) and HTTP SSE (`POST /api/v1/messages/send/stream`), plus OpenAI Audio Speech-compatible TTS (`POST /api/v1/characters/{id}/speak`) wired to character `voice_preset`. |
| **Interactive 2D Town Map & Time-Travel Replay** | Live SVG 2D town canvas (`/map`) with day/night & weather ambience, 12 interconnected scenes, travel-time road overlays, live character avatars/moods/actions, quick dispatch, and a `6h / 24h / 72h` time-travel replay bar (`GET /api/v1/town/replay`). |
| **Bi-Temporal Memory, Provenance & Safety** | PostgreSQL 18 16-way HASH-partitioned `memory_episodes` with `halfvec` HNSW + 4-signal RRF reranking + access-count anti-decay; bi-temporal `character_facts` & `person_memory_entries` with verbatim `source_quote` provenance and derived-summary cleanup; pre-write injection admission, deterministic crisis safety circuit (`CrisisGuard`), incognito mode isolation, sleep consolidation, and continuous Valence-Arousal emotion dynamics. |
| **In-Process Tooling, Declarative World Packs & Open Interop** | Zero-`eval()` Pydantic-validated `actions.yaml` + `WORLD_PACK_DIR` customization; 18 in-process async tools with parameter allowlists, server-side state injection, and natural-language ReAct tool memory summaries; optional A2A 1.0 Agent Card discovery (`/.well-known/agent.json`) and idle Eco auto-pause (`IDLE_AUTOPAUSE_MINUTES`). |
| **Dual-View Web Client, Zero-Key Demo & Dual Eval Suite** | React 19 web app split by RBAC into a clean resident companion view and a director/ops console. Set `LLM_MOCK_ENABLED=true` or use `docker-compose.demo.yml` to run locally without API keys. Includes offline benchmarks for systems efficiency (`scripts/eval_architecture.py`) and agent cognition/safety (`scripts/eval_behavior.py`). |
| **Production Observability** | OpenTelemetry GenAI Semantic Conventions + tail-sampling, Langfuse LLM tracing, Prometheus scraping for both `api` and `worker` (`:8001/metrics`), cross-instance Alertmanager rules, Grafana dashboards, and rotating Loki logs. |

---

## Quick Start

### Prerequisites
- **Docker & Docker Compose** (recommended), or **Python 3.13+ (`uv`)**, **Node.js 22+ (`pnpm 11+`)**, **PostgreSQL 18+ (`pgvector`)**, **Redis 8.0+**

### 0. 30-Second Zero-Config, Zero-Key Demo

```bash
docker compose -f docker-compose.demo.yml up -d
# Open http://localhost:80
#   Director console : admin / admin123
#   Companion view   : resident / resident123 (or one-click guest login)
```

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

### 1b. Zero-Bill Local Models (Ollama / LM Studio / vLLM)

```bash
# In .env (use host.docker.internal when running inside Docker):
OPENAI_API_KEY=ollama
OPENAI_BASE_URL=http://host.docker.internal:11434/v1
MODEL_CHAT=qwen2.5:14b
MODEL_UTILITY=qwen2.5:7b
EMBEDDING_MODEL_URL=http://host.docker.internal:11434/v1
MODEL_EMBEDDING=qwen3-embedding:8b
```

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
uv run python scripts/eval_behavior.py       # Offline behavioral & memory cognition harness
uv run ruff check src/ tests/ scripts/
uv run mypy src/ tests/
uv run pytest -q

# Frontend
cd ../frontend
pnpm install
pnpm run lint && pnpm run typecheck && pnpm run test:run && pnpm run build
```

---

## Documentation

- [Architecture Overview (ZH)](docs/architecture.md)
- [Architecture Decision Records (ADR)](docs/adr/README.md)
- [RFC Process & Archived RFCs (0001–0006)](docs/rfc/README.md)
- [API Specification](docs/api-spec.md)
- [Deployment & Operations Guide](docs/deployment.md)
- [Configuration Reference](docs/config-reference.md)
- [Contributing Guide](CONTRIBUTING.md)
- [Security Policy](SECURITY.md)
