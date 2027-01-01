<div align="center">

# Trellis

### Cited answers over your company's documents — one OpenRouter key, a clean Streamlit workspace.

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Streamlit](https://img.shields.io/badge/UI-Streamlit-FF4B4B?logo=streamlit&logoColor=white)](https://streamlit.io/)
[![OpenRouter](https://img.shields.io/badge/Models-OpenRouter-6366F1)](https://openrouter.ai/)
[![Qdrant](https://img.shields.io/badge/Vector%20DB-Qdrant-DC244C)](https://qdrant.tech/)

</div>

https://github.com/user-attachments/assets/91314a1f-4440-4a05-a6ca-80d4cf6a6fd2

> **About the name:** Trellis is the product and repository name.
> The Python package (`entsearch`), CLI command (`entsearch`), and default Qdrant collection
> (`enterprise_search`) keep their original identifiers so existing imports, scripts and
> collections continue to work.

## Current phase

**Phase 2 — OpenRouter-only migration, Trellis branding, Streamlit workspace and landing page: complete and verified offline.
Live OpenRouter inference is the remaining step and needs an API key.**

| Area | Status | Notes |
|---|---|---|
| Model provider migration | **Complete** | OpenAI, Cohere and Ollama integrations, SDK dependencies and references removed. Chat, embeddings, reranking and the eval judge all go through OpenRouter. |
| OpenRouter client | **Complete** | One `httpx` client (`src/entsearch/openrouter.py`) for `/chat/completions`, `/embeddings` and `/rerank`, with retries, friendly errors and attribution headers. |
| Offline demo mode | **Complete** | Without a key the app falls back to hashing embeddings, a lexical reranker and extractive answers, so the UI, tests and CI run with no network. |
| Streamlit UI | **Complete** | Trellis landing page + Apple-style Ask / Search / Library workspace in `streamlit_app.py` + `src/entsearch/ui.py`, including **How it works** flow buttons on both. Desktop and mobile layouts verified in Chrome (Playwright screenshots, zero console errors). |
| Standalone landing page | **Complete** | `landing/index.html` — static Trellis landing page with the same design system, an interactive **How it works** flow toggle, answer preview and workspace CTA (`?app=` override for deployment URLs). |
| API and CLI | **Complete** | FastAPI service is JSON-only (`/health`, `/search`, `/answer`, `/documents/{doc_id}`, `/`); CLI gained `entsearch ui`; text/Markdown/JSONL uploads are supported. |
| Access control | **Complete** | Retrieval-time ACL filter + post-retrieval check + explicit access-restricted refusal for other teams' questions, fail-closed by default, token gate in the UI/API. |
| Sample workspace | **Complete** | `data/demo_docs.jsonl`: 300 documents across 9 EnterpriseRAG-Bench sources — Confluence, GitHub, Jira, HubSpot, Google Drive, Linear, Fireflies, Gmail and Slack. Demo personas: Alice (engineering), Bob (sales), HR, Support and Admin. |
| Tests and lint | **Complete** | `uv run pytest` → **148 passed** offline; `uv run ruff check src tests scripts streamlit_app.py` → clean. |
| Live OpenRouter calls | **Pending API key** | No `OPENROUTER_API_KEY` was available in the build environment. Keyless requests were checked live (401 handling verified); request/response shapes are covered with `httpx.MockTransport`. |

### What changed in this phase

- **Removed:** `openai` and `cohere` Python dependencies, Ollama references, the old
  server-rendered HTML page (`web.py`) and its web tests.
- **Added:** `src/entsearch/openrouter.py` (the only model provider client),
  `src/entsearch/ui.py`, `streamlit_app.py`, `.streamlit/config.toml`,
  `landing/index.html`, `requirements.txt`, `data/sample_docs.jsonl`,
  `tests/test_openrouter.py` and `tests/test_ui.py`.
- **Rewritten:** configuration provider resolution (`auto | openrouter | offline`
  per stage), `OpenRouterEmbedder`, `OpenRouterReranker`, `OpenRouterAnswerGenerator`,
  the evaluation judge, `SearchService`, the FastAPI app, CLI `ui` command, loaders,
  Dockerfile, Compose file, CI workflow and `.env.example`.
- **UI:** Trellis branding; a landing page (eyebrow, hero, answer preview, **Open workspace**
  and **How it works** buttons) that flows into the workspace; a 5-step **How it works** flow
  card (Ask → Retrieve → Rerank → Answer → Verify) toggled from the landing page, the static
  `landing/index.html`, and the workspace header; one blue accent (`#0071e3`), warm canvas
  (`#f5f5f7`), white floating cards, system typography, segmented Ask / Search / Library
  tabs, segmented retrieval mode, pill buttons, custom citation/answer/source cards,
  expandable full documents, Markdown export, responsive sidebar, mobile support and
  friendly OpenRouter error notices.
- **Quality fixes:** Stopword-aware offline extractive answers, lexical reranker drops
  zero-relevance candidates while preserving fused scores when nothing matches, custom
  HTML is rendered with `st.html` so document text can never be interpreted as Markdown
  or HTML, and OpenRouter errors return HTTP 502 from the API.

## Overview

Trellis is a hybrid retrieval-augmented generation system for internal company knowledge
(GitHub, Confluence, Slack, Jira, Gmail, HubSpot, meeting notes). It combines semantic
vector search, BM25 lexical search, weighted reciprocal-rank fusion and a rerank model, then asks a
chat model for an answer that **must cite the numbered documents it used**. Answers without
a valid citation are retried once with a stricter instruction and flagged if still
unsupported; unsupported questions are refused instead of answered.

**OpenRouter is the only hosted model provider.** Embeddings, reranking, answer generation
and the evaluation judge all use the same `OPENROUTER_API_KEY` (embeddings and reranking can
alternatively run locally with the optional `sentence-transformers` providers):

| Stage | OpenRouter endpoint | Default model |
|---|---|---|
| Embeddings | `POST /api/v1/embeddings` | `openai/text-embedding-3-large` (3072 dims) |
| Reranking | `POST /api/v1/rerank` | `cohere/rerank-4-pro` |
| Answer generation | `POST /api/v1/chat/completions` | `openai/gpt-5-mini` |
| Evaluation judge | `POST /api/v1/chat/completions` | `openai/gpt-5-mini` |

`openai/cohere/...` above are OpenRouter model IDs, not separate providers or SDKs. Only one
small `httpx` client is installed in `src/entsearch/openrouter.py`; it handles retries,
errors and app-attribution headers.

Without a key, Trellis runs in **offline demo mode**:

| Stage | Offline fallback |
|---|---|
| Embeddings | `HashingEmbedder` (1024-dim hashing vectors) |
| Reranking | `LexicalReranker` (term coverage + proximity) |
| Answers | `ExtractiveAnswerGenerator` (best supporting sentences with citations) |
| Eval judge | Lexical proxy, labelled `lexical-proxy` |

The offline pipeline has the same shape and citation contract as the live one, so CI, tests
and local demos work with no network. Setting a key switches every stage to OpenRouter.
With the optional `local` extra (`uv sync --extra local`), `EMBEDDING_PROVIDER=sentence-transformers`
runs local dense embeddings (for example `sentence-transformers/all-MiniLM-L6-v2`) and
`RERANK_PROVIDER=cross-encoder` runs a local cross-encoder reranker (for example
`cross-encoder/ms-marco-MiniLM-L-6-v2`) without any OpenRouter calls.

## Retrieval-to-answer pipeline

```text
                        Question
                           │
                           ▼
              ┌────────────┴────────────┐
              ▼                         ▼
   Dense vector search          BM25 sparse search        (Qdrant, one round trip)
   OpenRouter/local embeddings  local sparse vectors
              └────────────┬────────────┘
                           ▼
              Weighted reciprocal rank fusion
              (HYBRID_SEMANTIC_WEIGHT / HYBRID_KEYWORD_WEIGHT)
                           ▼
          OpenRouter/local cross-encoder rerank
                           ▼
          Top context blocks + neighbour expansion
                           ▼
        OpenRouter chat with citation contract
                           ▼
          Citation validation ──► strict retry once
                           ▼
          Grounded answer + sources   |   Refusal
```

## Streamlit landing page and workspace

`streamlit_app.py` is the primary interface and deployment target. It opens on a **landing
page** with a Trellis nav bar, the heading *“Answers you can trace.”*, an answer preview card,
an **Open workspace** button and a **How it works** button that reveals the 5-step flow
card (Ask → Retrieve → Rerank → Answer → Verify). The same flow toggle is available in the
workspace header. `?view=workspace` opens the workspace directly.

`landing/index.html` is a standalone static version of the same landing page for hosting on
any static host; its workspace links default to `http://localhost:8501/?view=workspace` and
can be pointed at a deployment with `?app=https://your-app.example`. Open `streamlit_app.py`
for the full interactive product.

The workspace has three segmented tabs:

- **Ask** — persona-specific suggested questions (four answerable from that persona's
  sources and, for non-admin personas, two from another team's restricted sources), a single
  large search field, an answer card with citation chips, verification pill,
  latency/token/cost metadata, cited source cards with expandable full documents, and a
  Markdown export button. Restricted questions return an explicit “outside this persona's
  access” refusal without titles, snippets, citations or context.
- **Search** — inspect the raw ranked chunks (title, source, score, text) that the answer
  engine reads, with expandable full chunks.
- **Library** — index summary, upload Markdown / text / JSONL files, and load or reset the
  bundled 300-document sample workspace (9 sources).

The sidebar holds workspace status (provider mode, chunk count, active embedder, reranker,
answer model, collection), retrieval mode (Hybrid / Semantic / Keyword), reranking toggle,
result count, source filter and the access-token field when the workspace is private.

The interface uses system typography (SF Pro on macOS), one accent colour (`#0071e3`), a
warm grey canvas (`#f5f5f7`), white rounded cards and minimal chrome. On narrow screens
the sidebar collapses into a single expand control and the layout stacks into one column.

## Quick start

```bash
git clone https://github.com/sudeep-06/Trellis.git
cd Trellis
uv sync
cp .env.example .env          # add OPENROUTER_API_KEY, review access settings

# optional: create a local index from the bundled sample corpus
uv run entsearch ingest --path data/demo_docs.jsonl --recreate

uv run entsearch ui           # Trellis (Streamlit) at http://localhost:8501
```

You can also start with an empty index and click **Load sample workspace** on the page.

For live OpenRouter models, set `OPENROUTER_API_KEY` in `.env` and re-ingest with
`--recreate` if the embedding model/dimension changed. To use different models, pick IDs
from `https://openrouter.ai/api/v1/embeddings/models`,
`https://openrouter.ai/api/v1/rerank/models` or `https://openrouter.ai/models`.
For a free local semantic embedder and reranker, install the optional extra
(`uv sync --extra local`) and set `EMBEDDING_PROVIDER=sentence-transformers`,
`EMBEDDING_MODEL=sentence-transformers/all-MiniLM-L6-v2`,
`RERANK_PROVIDER=cross-encoder` and
`RERANK_MODEL=cross-encoder/ms-marco-MiniLM-L-6-v2`; see [Evaluation](#evaluation).

For an offline demo with no key (recommended for local UI exploration):

```bash
ALLOW_ANONYMOUS=true uv run entsearch ui
```

### Deployment

**Streamlit Community Cloud** — push the repository, choose `streamlit_app.py` as the main
file, add `OPENROUTER_API_KEY` in Secrets (plus `EMBEDDING_MODEL`, `ANSWER_MODEL`, … if you
change defaults), and deploy. `requirements.txt` is provided for this path.

**Docker**

```bash
docker compose up --build app              # UI + worker + Postgres + Redis + Qdrant
docker compose --profile api up            # optional FastAPI JSON API on http://localhost:8090
docker compose --profile ingest run --rm ingest   # benchmark ingestion into Qdrant
```

**AWS EKS (staging)** — Terraform provisions the VPC, EKS cluster, ECR, RDS PostgreSQL,
ElastiCache Redis, EFS, IRSA and cluster add-ons; a Helm chart deploys the API, UI,
Celery worker and a **self-hosted Qdrant StatefulSet**. GitHub Actions validates on every
push/PR and performs a gated staging deploy via OIDC (no static AWS keys). See
[docs/eks-deployment.md](docs/eks-deployment.md).

```bash
terraform -chdir=infra/terraform fmt -check -recursive
terraform -chdir=infra/terraform init -backend=false && terraform -chdir=infra/terraform validate
helm lint charts/trellis --values charts/trellis/values-staging.yaml
```

**Any container platform** — the `Dockerfile` runs Streamlit on `$PORT` (default `8501`),
reads `OPENROUTER_API_KEY` from the environment and stores the embedded Qdrant index under
`/data/qdrant`.

## Configuration

All settings come from environment variables or `.env`; see `.env.example` for the full
list. The important ones:

| Variable | Default | Purpose |
|---|---|---|
| `OPENROUTER_API_KEY` | empty | Enables OpenRouter models; empty = offline demo mode |
| `OPENROUTER_BASE_URL` | `https://openrouter.ai/api/v1` | API base URL |
| `OPENROUTER_SITE_URL`, `OPENROUTER_APP_NAME` | empty / `Trellis` | Optional attribution headers |
| `EMBEDDING_PROVIDER` | `auto` | `auto` \| `openrouter` \| `hashing` \| `sentence-transformers` |
| `EMBEDDING_MODEL`, `EMBEDDING_DIM` | `openai/text-embedding-3-large`, `3072` | Embedding model and vector size |
| `EMBEDDING_DEVICE` | empty | Optional torch device for `sentence-transformers` (`cpu`, `mps`, `cuda`) |
| `RERANK_PROVIDER`, `RERANK_MODEL` | `auto`, `cohere/rerank-4-pro` | `auto` \| `openrouter` \| `lexical` \| `cross-encoder` (local example: `cross-encoder/ms-marco-MiniLM-L-6-v2`) |
| `RERANK_DEVICE` | empty | Optional torch device for `cross-encoder` (`cpu`, `mps`, `cuda`) |
| `GENERATION_PROVIDER`, `ANSWER_MODEL` | `auto`, `openai/gpt-5-mini` | `auto` \| `openrouter` \| `extractive` |
| `JUDGE_MODEL` | `openai/gpt-5-mini` | Eval judge model |
| `QDRANT_URL`, `QDRANT_LOCAL_PATH`, `QDRANT_COLLECTION` | empty, `data/qdrant`, `enterprise_search` | Vector store |
| `RETRIEVAL_MODE`, `TOP_K`, `CANDIDATE_K` | `hybrid`, `8`, `50` | Retrieval |
| `HYBRID_SEMANTIC_WEIGHT`, `HYBRID_KEYWORD_WEIGHT` | `8.0`, `1.0` | Weighted RRF branch weights for hybrid retrieval (8:1 tuned default; `1.0`/`1.0` = Qdrant equal weights) |
| `CHUNK_STRATEGY`, `CHUNK_SIZE`, `CHUNK_OVERLAP` | `record`, `1200`, `150` | Chunking |
| `UPLOAD_DIR`, `SAMPLE_CORPUS_PATH` | `data/uploads`, `data/demo_docs.jsonl` | UI uploads and sample workspace (set `data/sample_docs.jsonl` for the smaller 12-document fixture) |
| `AUTH_MODE` | `tokens` | `tokens` (static dev tokens) \| `oidc` (Keycloak JWTs + SSO, fail closed) |
| `ACCESS_TOKENS`, `ALLOW_ANONYMOUS` | empty, `false` | Static token auth (only in `tokens` mode; ignored in `oidc` mode) |
| `OIDC_ISSUER`, `OIDC_AUDIENCE` | empty, `trellis` | Keycloak realm issuer URL and API token audience |
| `OIDC_CLIENT_ID`, `OIDC_REDIRECT_URI` | empty | Public PKCE client and exact Streamlit callback URL |
| `OIDC_GROUPS_CLAIM`, `OIDC_ADMIN_ROLE` | `groups`, `trellis:admin` | JWT claim carrying ACL groups; role granting `group:all` |
| `DATABASE_URL`, `REDIS_URL` | empty, empty | PostgreSQL job store and Celery broker; empty = local runner + memory store |
| `CELERY_BROKER_URL`, `CELERY_RESULT_BACKEND` | `REDIS_URL` | Optional broker/backend overrides |
| `INGEST_QUEUE`, `JOB_TIMEOUT_S`, `JOB_RETRY_MAX_RETRIES` | `ingest`, `900`, `3` | Celery queue and retry settings |
| `CONNECTOR_ENCRYPTION_KEY`, `CONNECTOR_ENCRYPTION_KEY_FILE` | empty | AES-256-GCM key for encrypted OAuth tokens and webhook secrets |
| `WEBHOOK_REPLAY_WINDOW_S`, `CONNECTOR_BACKFILL_CHUNK_SIZE` | `300`, `50` | Webhook replay window and backfill batch size |

`auto` uses OpenRouter when a key is configured and the offline fallback otherwise. An
explicit `openrouter` provider with no key fails fast with a clear error. Changing the
embedding model or dimension requires re-ingesting with `--recreate`. For a local semantic
embedder with no API key, install the optional extra (`uv sync --extra local`), set
`EMBEDDING_PROVIDER=sentence-transformers` and `EMBEDDING_MODEL=sentence-transformers/all-MiniLM-L6-v2`
(384 dimensions; optionally `EMBEDDING_DEVICE=mps` on Apple Silicon), then ingest with
`--recreate`. For an opt-in local reranker, set `RERANK_PROVIDER=cross-encoder` and
`RERANK_MODEL=cross-encoder/ms-marco-MiniLM-L-6-v2` (optionally `RERANK_DEVICE=mps`); the
cross-encoder trades roughly 35x p50 latency for higher precision and citation accuracy in
the benchmark below. Hybrid retrieval uses Qdrant weighted RRF with a semantic-heavy 8:1
default (`HYBRID_SEMANTIC_WEIGHT=8.0`, `HYBRID_KEYWORD_WEIGHT=1.0`); set both to `1.0` for
equal-weight RRF, or pass `--semantic-weight` / `--keyword-weight` to `entsearch eval`.
`.env.example` sets `ALLOW_ANONYMOUS=true` for local demos only; the code
default remains `false`.

## Command line

```bash
uv run entsearch ui                                    # Trellis Streamlit workspace
uv run entsearch ingest --path data/demo_docs.jsonl --recreate
uv run entsearch search "rollback perf-canary" --mode hybrid
uv run entsearch ask "How do I roll back perf-canary?" --json
uv run entsearch health
uv run entsearch eval --questions data/questions.jsonl --modes hybrid,semantic,keyword
uv run entsearch serve --port 8000                     # FastAPI JSON API
```

`entsearch ask --json` now includes token/cost `usage` in its output.

## JSON API

The FastAPI service (`src/entsearch/api.py`) exposes:

- `GET /` — service name, version and endpoint list
- `GET /health` — index and provider status, including configured models
- `POST /search` — hybrid/semantic/keyword retrieval with timings
- `POST /answer` — cited answer, citations, contexts, verification flags, latency and usage
- `GET /documents/{doc_id}` — full document text for a source panel
- `POST /ingest` — queue uploaded `.txt`/`.md`/`.jsonl` files for background ingestion (`202` + `job_id`)
- `GET /jobs`, `GET /jobs/{job_id}` — inspect job status, result and errors
- `POST /webhooks/{provider}` — provider-signed webhook (`slack`, `github`, `confluence`, `gdrive`)
- `GET /connectors`, `POST /connectors/{provider}`, `POST /connectors/{provider}/backfill` — admin connector management

In `tokens` mode callers authenticate with `Authorization: Bearer <token>` or `X-API-Key`;
in `oidc` mode they present a Keycloak JWT in `Authorization: Bearer <token>`. OpenRouter
failures are returned as HTTP `502` with a concise message. The interactive docs are at `/docs`.

## Access control

Two layers, both required:

1. **Retrieval filter** — every chunk carries an `acl` group list in its Qdrant payload and
   the query filters on the caller's groups, so hidden documents never enter the candidate
   set.
2. **Post-retrieval check** — every retrieved chunk, including expanded neighbour chunks,
   is checked again against the caller's groups before it reaches the prompt or citations.

Documents get their ACL from `config/access_policy.json` (`source_type_groups`) or an
explicit `allowed_groups` field. `group:all` marks public documents and is also the admin
marker. The demo policy maps GitHub, Jira and Linear to `group:engineering`; HubSpot and
Gmail to `group:sales`; Google Drive and Fireflies to `group:hr`; and Confluence and Slack
to `group:support`. The demo personas are Alice (engineering), Bob (sales), HR, Support and
Admin (sees everything).

When a non-admin question strongly matches documents behind another team's ACL, the answer
service refuses with `ACCESS_REFUSAL` (`access_restricted=true`, `refused=true`) instead of
a generic not-found response. The refusal carries no citations, contexts or retrieved doc
ids, and the UI labels it **Outside access** rather than **Not in documents**. Malformed
`ACCESS_TOKENS` or invalid OIDC settings stop startup rather than failing open.

### Enterprise IAM (Keycloak OIDC / SAML 2.0)

Set `AUTH_MODE=oidc` to replace static tokens with Keycloak-issued OIDC JWTs. Keycloak
brokers SAML 2.0 or external OIDC identity providers, so the app only verifies JWT
signatures against JWKS (with caching and rotation), `iss`, `aud`, `exp`, `nbf` and
allowed asymmetric algorithms (`RS*`, `ES*`, `PS*`). Group/role claims become
`Principal.groups` and feed the same two ACL layers above; `OIDC_ADMIN_ROLE` grants the
admin `group:all` marker. The Streamlit workspace uses Authorization Code + PKCE (S256)
with a single-use `state` and `nonce`, and shows a **Sign in with SSO** gate instead of
the token field. `ALLOW_ANONYMOUS` and `ACCESS_TOKENS` are ignored in `oidc` mode.

See [docs/keycloak.md](docs/keycloak.md) for realm, client, mapper and SAML broker setup.

### Background ingestion queue

With `DATABASE_URL` and `REDIS_URL` set, uploads from the Library tab and `POST /ingest`
create a durable job in PostgreSQL and are processed by Celery workers
(`celery -A entsearch.tasks.celery_app worker --queues=ingest`). Job records carry status,
attempts, results and errors; transient failures retry with exponential backoff.
Incremental document jobs delete a document's old Qdrant chunks before upserting new ones,
and `sparse_stats` keeps BM25 corpus statistics in PostgreSQL with a
`rebuild_sparse_stats` reconciliation job. Without a database or broker, the same code
runs via a local thread runner with an in-memory store so offline demos and tests need no
external services. See [docs/ingestion-queue.md](docs/ingestion-queue.md).

### Real data connectors

Slack, GitHub, Confluence and Google Drive sync through signed webhooks plus OAuth-backed
backfill. Webhook signatures and replay windows are checked before delivery-ID
deduplication; credentials are encrypted with AES-256-GCM in PostgreSQL; ACL groups
(`channel:`, `repo:`, `team:`, `space:`, `group:`, `user:`, `domain:`) map directly to the
Keycloak JWT claims used by retrieval filters. Permission changes emit tombstones for
affected documents and trigger a backfill. See [docs/connectors.md](docs/connectors.md).

## Evaluation

Evaluation separates retrieval quality from answer quality and records the full
configuration for reproducibility (latency percentiles, recall@k, precision, nDCG, MRR,
context precision/recall, citation accuracy/validity/coverage, factuality and refusal rate).
With an OpenRouter key the judge model grades factuality and correctness through
`/chat/completions` with JSON output; offline the judge falls back to a lexical proxy and
labels itself `lexical-proxy`. `scripts/fetch_data.py` downloads the EnterpriseRAG-Bench
questions, gold documents and source slices.

### Measured results (2026-12-30): fusion weights and local cross-encoder

These are real local measurements, not targets. **Shared configuration:** EnterpriseRAG-Bench
v1.0.0 `questions.jsonl` — all **500 questions** (470 with gold documents, 30 without);
Qdrant v1.20.3 (local Docker) index of **9,647 documents / 68,928 chunks** — all 722 gold
documents plus 1,000 background documents per source (9 sources), deduplicated; local
`sentence-transformers:all-MiniLM-L6-v2:384` embeddings (CPU), `top_k=8`, `candidate_k=50`,
record chunking 1200/150, weighted RRF (Qdrant `RrfQuery`, default `k=2`), **extractive**
answers and the **lexical-proxy** judge (`OPENROUTER_API_KEY` empty, no OpenRouter calls).
Only the RRF weights and reranker differ between these runs. Python 3.12.16,
`qdrant-client` 1.20.1, `sentence-transformers` 6.3.0, PyTorch 2.16.0, Apple M1, macOS arm64.

**Weight sweep (lexical reranker, keyword weight fixed at 1.0):**

| Semantic weight | Precision@8 | Recall@8 | nDCG@8 | Citation accuracy | Citation validity | Report (`results/`) |
|---:|---:|---:|---:|---:|---:|---|
| 1.0 (prior equal-weight default) | 0.216 | 0.751 | 0.654 | 0.346 | 1.000 | `eval-20261230-105004.json` |
| 1.5 | 0.219 | 0.758 | 0.659 | 0.351 | 1.000 | `eval-20261230-103433.json` |
| 2.0 | 0.223 | 0.761 | 0.661 | 0.356 | 1.000 | `eval-20261230-103459.json` |
| 3.0 | 0.231 | 0.775 | 0.670 | 0.366 | 1.000 | `eval-20261230-103524.json` |
| 5.0 | 0.253 | 0.811 | 0.692 | 0.389 | 1.000 | `eval-20261230-103548.json` |
| 6.0 | 0.255 | 0.811 | 0.696 | 0.395 | 1.000 | `eval-20261230-103907.json` |
| 7.0 | 0.254 | 0.809 | 0.698 | 0.398 | 1.000 | `eval-20261230-103935.json` |
| 8.0 | 0.254 | 0.814 | 0.705 | 0.407 | 0.998 | `eval-20261230-105027.json` |
| 10.0 | 0.251 | 0.812 | 0.707 | 0.417 | 0.998 | `eval-20261230-104001.json` |
| 12.0 | 0.250 | 0.810 | 0.709 | 0.412 | 0.996 | `eval-20261230-104028.json` |
| 20.0 | 0.243 | 0.795 | 0.707 | 0.406 | 0.996 | `eval-20261230-103815.json` |

Semantic-heavy fusion improves precision, recall, nDCG and citation accuracy up to about
8:1. **8:1 is the default hybrid weighting** and was used for the reranker test because it
has the highest recall@8 in the sweep and a strong precision/citation-accuracy balance.
10:1 has marginally higher citation accuracy (0.417 vs 0.407) and nDCG@8 (0.707 vs 0.705),
but lower precision and recall (0.251/0.812 vs 0.254/0.814) and the same validity (0.998).

**Final controlled comparison (same-session runs on the same index):**

| Configuration | Fusion (sem:kw) | Reranker | Precision@8 | Recall@8 | nDCG@8 | MRR | Citation accuracy | Citation validity | p50 latency | p95 latency |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Prior default (1:1 RRF) | 1:1 | lexical | 0.216 | 0.751 | 0.654 | 0.655 | 0.346 | 1.000 | 26.22 ms | 52.37 ms |
| **New default (8:1 RRF)** | **8:1** | **lexical** | **0.254** | **0.814** | **0.705** | **0.701** | **0.407** | **0.998** | **27.43 ms** | **45.71 ms** |
| Opt-in best-quality config | 8:1 | cross-encoder | 0.273 | 0.806 | 0.755 | 0.781 | 0.452 | 0.992 | 957.92 ms | 1,500.88 ms |

- **Best-quality vs prior 1:1 default:** precision@8 **+0.057 (+26.3%)**, recall@8 **+0.055 (+7.3%)**,
  nDCG@8 **+0.101 (+15.4%)**, MRR **+0.126 (+19.2%)**, citation accuracy **+0.105 (+30.3%)**;
  context precision/recall 0.420/0.784 vs 0.330/0.722. Latency rises from 26.22 ms to
  957.92 ms p50 (**36.5x**) and 52.37 ms to 1,500.88 ms p95 (**28.7x**). The cross-encoder
  stage alone has p95 1,309.18 ms; the 500-question run took 516.8 s vs 15.1 s.
- **Best-quality config details:** `RERANK_PROVIDER=cross-encoder`,
  `RERANK_MODEL=cross-encoder/ms-marco-MiniLM-L-6-v2`, `RERANK_DEVICE=mps`, batch size 32,
  `HYBRID_SEMANTIC_WEIGHT=8.0`, `HYBRID_KEYWORD_WEIGHT=1.0`. Latency is end-to-end
  `SearchService.answer()` excluding model load and two warm-up calls; only MPS was measured
  for the full cross-encoder run.
- **New default (fusion tuning alone):** 8:1 with the lexical reranker raises precision@8 by
  17.5%, recall@8 by 8.3%, nDCG@8 by 7.7% and citation accuracy by 17.5% at essentially
  unchanged latency (p50 27.43 ms, p95 45.71 ms).
- **Tradeoffs:** the cross-encoder has slightly lower recall@8 than the new 8:1 lexical
  default (0.806 vs 0.814), lowers citation validity from 0.998 to 0.992 (496/500 valid
  answers), and refuses 2 of 30 no-ground-truth questions vs 1 for the new default and 0 for
  the prior default. Against the new 8:1 lexical default, p50 rises from 27.43 ms to
  957.92 ms (~35x) and p95 from 45.71 ms to 1,500.88 ms (~33x). The cross-encoder stays
  opt-in via `RERANK_PROVIDER=cross-encoder`; defaults are 8:1 RRF with the existing `auto`
  reranker behavior (lexical offline).
- **Baseline note:** the 2026-12-29 MiniLM hybrid run measured 0.216/0.754/0.346 with p50
  29.45 ms. The same-session 1:1 rerun above (0.216/0.751/0.346) is used for all deltas, so
  small differences from the earlier run are run-to-run variation.
- **Not measured:** OpenRouter-backed embeddings/rerank, LLM-judge factuality and correctness
  (`correctness = null`; `factuality` is the labelled lexical proxy only), or cloud/EKS latency.

Reproduce (ingest the same corpus with MiniLM and `--recreate` first; install the local
backend once with `uv sync --extra local`; omit `HF_HUB_OFFLINE=1` for the first download if
the model is not cached yet):

```bash
export HF_HUB_OFFLINE=1 OPENROUTER_API_KEY= \
  EMBEDDING_PROVIDER=sentence-transformers \
  EMBEDDING_MODEL=sentence-transformers/all-MiniLM-L6-v2 \
  EMBEDDING_DEVICE=cpu GENERATION_PROVIDER=extractive \
  RERANK_PROVIDER=lexical QDRANT_URL=http://127.0.0.1:6333

# New default: 8:1 RRF + lexical reranker (use --semantic-weight to sweep other weights)
uv run entsearch eval --questions data/questions.jsonl --modes hybrid --top-k 8 --warmup 2

# Opt-in local cross-encoder on MPS (~35x p50 latency vs lexical)
RERANK_PROVIDER=cross-encoder \
RERANK_MODEL=cross-encoder/ms-marco-MiniLM-L-6-v2 RERANK_DEVICE=mps \
uv run entsearch eval --questions data/questions.jsonl --modes hybrid --top-k 8 --warmup 2
```

Raw reports are the gitignored `results/eval-20261230-105004.json` (prior 1:1 default),
`results/eval-20261230-105027.json` (new 8:1 lexical default) and
`results/eval-20261230-104930.json` (opt-in 8:1 cross-encoder); the remaining sweep reports
are named in the table.

### Earlier embedder comparison (2026-12-29)

These are real local measurements, not targets. **Shared configuration:** EnterpriseRAG-Bench
v1.0.0 `questions.jsonl` — all **500 questions** (470 with gold documents, 30 without);
Qdrant v1.20.3 (local Docker) index of **9,647 documents / 68,928 chunks** — all 722 gold
documents plus 1,000 background documents per source (9 sources, from the `*_slice_0001.zip`
archives), deduplicated; `top_k=8`, `candidate_k=50`, record chunking 1200/150, **lexical**
reranking, **extractive** answers and the **lexical-proxy** judge (`OPENROUTER_API_KEY` empty,
no OpenRouter calls). Only the dense embedder differs between the two runs:

- **`hashing:1024`** — deterministic feature-hashing baseline (offline, lexical features).
- **`sentence-transformers:all-MiniLM-L6-v2:384`** — local semantic model
  (`sentence-transformers` 6.3.0, PyTorch 2.16.0, cached weights, CPU, 384-dim normalized
  embeddings).

Python 3.12.16, `qdrant-client` 1.20.1, Apple M1, macOS arm64.

| Embedder | Mode | Precision@8 | Recall@8 | Citation accuracy | Citation validity | p50 latency | p95 latency |
|---|---|---:|---:|---:|---:|---:|---:|
| `hashing:1024` | Hybrid | 0.215 | 0.753 | 0.349 | 1.000 | 23.18 ms | 45.12 ms |
| `hashing:1024` | Semantic | 0.083 | 0.253 | 0.151 | 0.980 | 18.64 ms | 39.16 ms |
| `hashing:1024` | Keyword | 0.208 | 0.734 | 0.335 | 1.000 | 13.93 ms | 17.30 ms |
| `all-MiniLM-L6-v2` | Hybrid | 0.216 | 0.754 | 0.346 | 1.000 | 29.45 ms | 46.90 ms |
| `all-MiniLM-L6-v2` | Semantic | 0.227 | 0.695 | 0.368 | 0.994 | 24.66 ms | 31.67 ms |
| `all-MiniLM-L6-v2` | Keyword | 0.208 | 0.734 | 0.335 | 1.000 | 14.88 ms | 21.35 ms |

- **Precision@8 / Recall@8** — document-level means over the 470 graded questions.
- **Citation accuracy** — share of cited documents that are gold documents, averaged over
  the 470 graded questions (0 when an answer cites nothing). **Citation validity** — share
  of all 500 answers carrying at least one non-unverified citation marker.
- **Latency** — end-to-end `SearchService.answer()` per question (query embedding, Qdrant
  retrieval/RRF, rerank, context expansion, answer generation, citation validation),
  excluding two warm-up calls per mode and ingestion; local single-client timings on Apple
  M1, not cloud or EKS latency. The MiniLM run includes local CPU query-embedding time.
- **Comparison:** local MiniLM raises semantic-mode precision@8 from 0.083 to 0.227 and
  recall@8 from 0.253 to 0.695; hybrid precision/recall moves from 0.215/0.753 to
  0.216/0.754, with citation accuracy 0.346 vs 0.349. Keyword metrics are identical
  because that mode does not use the dense embedder.
- **Not measured:** OpenRouter-backed embeddings/rerank, LLM-judge factuality and
  correctness (`correctness = null`; `factuality` is the labelled lexical proxy only).

Reproduce (ingest the same corpus with the selected embedder and `--recreate` first; install
the local backend once with `uv sync --extra local`):

```bash
# Local sentence-transformers run
HF_HUB_OFFLINE=1 OPENROUTER_API_KEY= \
EMBEDDING_PROVIDER=sentence-transformers \
EMBEDDING_MODEL=sentence-transformers/all-MiniLM-L6-v2 \
EMBEDDING_DEVICE=cpu RERANK_PROVIDER=lexical GENERATION_PROVIDER=extractive \
QDRANT_URL=http://127.0.0.1:6333 uv run entsearch eval \
  --questions data/questions.jsonl --modes hybrid,semantic,keyword --top-k 8

# Hashing baseline (re-ingest with EMBEDDING_PROVIDER=hashing EMBEDDING_DIM=1024 first)
OPENROUTER_API_KEY= EMBEDDING_PROVIDER=hashing EMBEDDING_DIM=1024 \
RERANK_PROVIDER=lexical GENERATION_PROVIDER=extractive \
QDRANT_URL=http://127.0.0.1:6333 uv run entsearch eval \
  --questions data/questions.jsonl --modes hybrid,semantic,keyword --top-k 8
```

The raw reports are the gitignored `results/eval-20261229-172000.json` (hashing, 3,285 bytes)
and `results/eval-20261229-185015.json` (MiniLM, 3,339 bytes).

## Tests

```bash
uv run ruff check src tests scripts streamlit_app.py
uv run pytest
```

The suite is fully offline:

- `tests/test_openrouter.py` — OpenRouter client request shapes, headers, retries, errors,
  embed/rerank ordering, local sentence-transformers/cross-encoder adapters and provider
  resolution using `httpx.MockTransport`.
- `tests/test_llm_paths.py` — strict citation retry, refusal, usage accumulation and
  OpenRouter reranker ordering with fake clients.
- `tests/test_ui.py` — pure HTML/formatting/auth helpers plus headless Streamlit
  `AppTest` runs (landing page, **How it works** flow toggle on landing and workspace,
  Open workspace transition, sample workspace, question answering, private workspace gate,
  friendly OpenRouter error) and static landing assertions.
- `tests/test_api.py` — JSON API endpoints, document security, validation and headers.
- `tests/test_oidc.py` — OIDC config fail-closed checks, JWKS discovery/rotation, JWT claim
  validation, PKCE login flow, API ACL enforcement with Keycloak tokens, and UI callback/expiry.
- `tests/test_jobs.py` — job store CRUD and migrations, incremental upsert/delete without
  orphan chunks, BM25 stats rebuild, Celery task routing, API `/ingest` + `/jobs`, and UI
  job history.
- `tests/test_connectors.py` — AES-GCM credential encryption, OAuth/GitHub App JWT,
  signed webhooks for all four providers, delivery dedupe, ACL revocation/backfill, and
  admin connector endpoints.
- `tests/test_smoke.py`, `tests/test_access_control.py`, `tests/test_chunking.py`,
  `tests/test_citations.py`, `tests/test_metrics.py` — pipeline, ACL, chunking, citation and
  metric tests.

Current result: **148 passed**, `ruff` clean; `terraform validate` and
`helm lint` / `kubeconform` clean.

## Project structure

```text
streamlit_app.py              Streamlit entry point (Trellis landing + workspace)
landing/index.html            Static Trellis landing page with flow toggle and CTA
src/entsearch/
  ui.py                       Streamlit interface, CSS and pure render helpers
  openrouter.py               Single httpx client for chat/embeddings/rerank
  config.py                   Settings + provider resolution (auto/openrouter/offline)
  embeddings.py               OpenRouterEmbedder, SentenceTransformersEmbedder, HashingEmbedder
  rerank.py                   OpenRouterReranker, CrossEncoderReranker, LexicalReranker
  answer.py                   OpenRouterAnswerGenerator, ExtractiveAnswerGenerator
  service.py                  Shared search/ingest/answer service
  api.py                      FastAPI JSON service
  cli.py                      entsearch CLI (ui, ingest, ask, search, eval, serve)
  loaders.py                  JSONL, benchmark .txt directories, .txt/.md uploads
  eval/                       Metrics, runner and OpenRouter-backed judge
  retrieve.py, sparse.py, store.py, chunking.py, access.py, models.py
  oidc.py                     Keycloak JWT verification and PKCE login flow
  db.py                       PostgreSQL job store + migrations, memory fallback
  jobs.py                     JobManager, local runner and Celery dispatch
  tasks.py                    Celery app and retryable ingestion task
  migrations/                 001 jobs/storage, 002 connector installations & dedupe
  connectors/                 Slack, GitHub, Confluence, Drive + OAuth, AES-GCM, service
config/access_policy.json     Source type → group mapping
data/demo_docs.jsonl          Bundled 300-document demo workspace (9 sources)
data/sample_docs.jsonl        Smaller 12-document sample workspace
docs/keycloak.md              Keycloak realm, client, mapper and SAML broker setup
docs/ingestion-queue.md       PostgreSQL/Celery operations and job lifecycle
docs/connectors.md            OAuth, webhook and ACL setup for all four connectors
docs/eks-deployment.md        EKS Terraform, Helm, Qdrant StatefulSet and CI/CD operations
.streamlit/config.toml        Light Apple-style theme and server defaults
tests/                        Offline pytest suite (148 tests)
Dockerfile, docker-compose.yml, requirements.txt
.github/workflows/            ci.yml, terraform-plan.yml, deploy-staging.yml
infra/terraform/              EKS, RDS, ElastiCache, EFS, ECR, IRSA, add-ons
charts/trellis/               API, UI, worker and self-hosted Qdrant StatefulSet
```

## Known limitations and next steps

- **Live OpenRouter inference has not been executed in this environment** because no API
  key was available; only keyless 401 handling and mock-transport tests ran. Next step:
  set `OPENROUTER_API_KEY` in `.env` and run `uv run python scripts/verify_live.py` to
  check live ingestion, health, hybrid search, a cited answer and an unsupported-question
  refusal; optionally run `entsearch eval` with the judge model.
- Embedded Qdrant (`QDRANT_LOCAL_PATH`) is single-process. Use `QDRANT_URL` (Docker
  Compose or an external Qdrant server) for multiple replicas. On EKS the chart deploys a
  **self-hosted Qdrant StatefulSet** with persistent gp3 volumes (no Qdrant Cloud).
- **Live EKS apply has not been executed here** — it requires your AWS account, OIDC role,
  S3 state bucket, Keycloak realm and DNS. Terraform/Helm/CI templates are locally
  validated; follow [docs/eks-deployment.md](docs/eks-deployment.md) to run the gated
  staging deployment.
- Offline demo answers are extractive snippets, not generated prose. They exercise the
  citation/refusal path but are intentionally labelled as offline demo mode in the UI.
- Changing `EMBEDDING_MODEL`/`EMBEDDING_DIM` requires re-ingesting with `--recreate`.
