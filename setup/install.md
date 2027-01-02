# Setup Guide

> **Prefer automated install?** Run `curl -sSL https://raw.githubusercontent.com/ClaudioDrews/memory-os/main/setup.sh | bash` — one command, 10 phases, fully idempotent. This manual guide is kept for reference and troubleshooting.

> Step-by-step installation of the Memory OS stack. Assumes Hermes Agent is already installed and configured.

## Prerequisites

- Hermes Agent 0.14.0+ (tested on 0.15.2)
- Python 3.11+
- Docker 24.0+
- OpenRouter API key **only if using OpenRouter as embedding backend** (Ollama/vLLM/llama.cpp local providers do not require a key — see [Layer 5: Qdrant](../layers/05-qdrant.md))
- 16 GB RAM recommended (8 GB minimum)

## Installation

### 1. Icarus Plugin (bundled)

A **symlink** into the repo keeps the installed plugin identical to the checkout,
so edits here are what Hermes loads:

```bash
ln -sfn "$(pwd)/icarus" ~/.hermes/plugins/icarus
```

A plain copy (`cp -r icarus/ ~/.hermes/plugins/icarus/`) is the portable install; it will **not** see later repo edits until recopied.

The plugin runs inside the **Hermes runtime**, not your system Python. Its
dependencies come from `requirements.txt` and the Hermes installer ships `uv`,
so the reliable command is one of these, depending on the Hermes version:

```bash
# Hermes before v1.0: its own venv, uv in ~/.hermes/bin
~/.hermes/bin/uv pip install --python ~/.hermes/hermes-agent/venv/bin/python -r requirements.txt

# Hermes v1.0: a standalone interpreter and uv under ~/.hermes/tools (no venv)
~/.hermes/tools/uv-*/uv pip install --python ~/.hermes/tools/python-*/bin/python3 -r requirements.txt
```

If more than one version sits under `~/.hermes/tools`, use the newest.

The scheduled scripts (section 8) run with the **system** `python3` from
crontab, so they need the same requirements installed there:

```bash
python3 -m pip install --break-system-packages -r requirements.txt
```

`bash setup.sh` does both for you; these two commands are what it runs.

After `hermes update`, re-apply `modifications/session_search_tool.py.diff` so `session_search(profile=...)` stays fail-closed (does not fall back to the default profile's `state.db`).

Native Redis (`redis-conf/redis.conf`, gitignored because it holds `requirepass`) must use `maxmemory-policy noeviction` so ARQ keys are not LRU-evicted. `worker.env` is also gitignored; copy `worker.env.example`.

### 2. Database Setup

Install the Python dependencies first:

```bash
pip install -r requirements.txt
```

Memory OS requires two SQLite databases with FTS5 full-text search indexes:
`state.db` (session history, lineage, reflection budget) and `memory_store.db`
(facts, entities, memory banks). The setup script creates both with idempotent
`CREATE TABLE IF NOT EXISTS` statements — safe to run multiple times.

```bash
python setup/setup_db.py
```

**What it creates:**

| Database | Tables |
|---|---|
| `state.db` | `lineage`, `reflection_budget` (Hermes creates and migrates its own session tables in the same file) |
| `memory_store.db` | `entities`, `facts`, `facts_fts` (FTS5), `fact_entities`, `memory_banks` |

Options:

```bash
python setup/setup_db.py --dry-run          # preview without executing
python setup/setup_db.py --state-db /custom/path/state.db
python setup/setup_db.py --memory-db /custom/path/memory_store.db
```

Environment variables override defaults:

```bash
export STATE_DB_PATH=/home/your-user/.hermes/state.db
export MEMORY_STORE_PATH=/home/your-user/.hermes/memory_store.db
```

### 3. Enable Icarus in Hermes Config

Copying `icarus/` into `~/.hermes/plugins/icarus` is not enough: Hermes 0.21+
treats user plugins as opt-in. `bash setup.sh` runs the enable step for you.

```bash
hermes plugins enable icarus
```

That writes `plugins.enabled: [icarus]` in `~/.hermes/config.yaml` (not a
top-level `enabled:` list). Then restart the gateway if it is installed as a
service:

```bash
hermes gateway restart    # skip if `hermes gateway status` says it is not running
```

CLI `hermes chat` loads enabled plugins in-process without a gateway.

Verify the plugin loaded:

```bash
hermes plugins list
# → icarus  enabled  0.3.0
hermes plugins show icarus
# → Status: enabled
```

### 4. Docker Infrastructure

The compose file lives in the `docker/` directory of this repository and must be run **in-place** — the worker build context (`./worker`) is relative to the compose file location.

```bash
# Navigate to the docker directory inside your clone
cd /path/to/memory-os/docker

# Create .env with required variables
cat > .env << EOF
# Required only for OpenRouter embedding backend; safe to leave empty for local providers
OPENROUTER_API_KEY=sk-or-...
REDIS_PASSWORD=$(openssl rand -hex 16)
# Optional overrides (defaults shown)
EMBEDDING_DIMS=4096
COLLECTION_NAME=knowledge_base
LOG_LEVEL=INFO
EOF

# Optional — if you want the Docker stack to use your existing production
# directories instead of local test volumes, uncomment and set these:
# MEMORY_OS_WIKI_PATH=/home/your-user/vault/wiki
# MEMORY_OS_HERMES_HOME=/home/your-user/.hermes
# MEMORY_OS_FABRIC_DIR=/home/your-user/vault/fabric
# ⚠️  Do NOT set these to production paths unless you understand the risk.
#     The worker mounts /fabric and /hermes as read-write.

# Start the stack
docker compose up -d
```

Verify all three services are running (run from the same `docker/` directory as the block above — a bare `docker compose` from the repository root will not find the file):

```bash
docker compose ps
# → Should show redis, qdrant, and worker all with Status: Up

curl -s http://localhost:6333/healthz  # → {"title":"ok","version":"1.17.1"}
redis-cli -a "$REDIS_PASSWORD" ping    # → PONG
```

### 5. Environment Variables

Two places read embedding settings, and they are different files:

| Consumer | File |
|---|---|
| Worker/container (ingestion, reflection) | the Compose env file, `~/.hermes/memory-os-compose.env` (created by `setup.sh`; `docker/.env` if you started the stack by hand) |
| Icarus plugin / context enhancer (query time) | the Hermes profile `.env`, e.g. `~/.hermes/.env` |

Set both when you change provider, or the ingestion side and the query side will
disagree. `bash setup.sh` copies the values it finds (environment first, then
`~/.hermes/.env`) into the Compose env file for you.

**Local embedding provider (no key):** point the worker at an OpenAI-compatible
endpoint and make `EMBEDDING_DIMS` match the model, before the first start:

```bash
export EMBEDDING_API_BASE=http://host.docker.internal:11434/v1   # Ollama on the host
export EMBEDDING_MODEL=qwen3-embedding:0.6b      # ollama pull qwen3-embedding:0.6b
export EMBEDDING_DIMS=1024
export EMBEDDING_API_KEY=            # not needed for a local endpoint
bash setup.sh
```

Use a multilingual model. `nomic-embed-text` (768) works for English, but on
Portuguese it ranked an unrelated conversation above the right one and no
threshold separated related from unrelated text; `qwen3-embedding:0.6b` and
`bge-m3` did.

**Relevance thresholds.** Wiki chunks and past conversations are injected only
above a cosine threshold, and each model has its own scale. `setup.sh` writes
measured values for the configured model to the profile `.env`
(`ICARUS_WIKI_SCORE_THRESHOLD`, `SESSION_SCORE_THRESHOLD`): 0.45 and
0.61 for `qwen3-embedding:0.6b` (wiki, conversations), 0.42 for `bge-m3`, 0.40
for `qwen/qwen3-embedding-8b` and 0.55 for models it has no measurement for.
A re-run replaces both values with the ones measured for the configured
model, so switching models and running the installer again is enough.

The collection is created with `EMBEDDING_DIMS` dimensions on first start; if you
change the model afterwards, recreate the collection (see Troubleshooting).
`host.docker.internal` resolves on Docker Desktop, and on Linux because the
Compose file maps it to the host gateway.

> ⚠️ **A local Ollama listens on `127.0.0.1` only, which the worker cannot
> reach.** Inside the container `127.0.0.1` is the container itself, so the
> worker's embedding calls fail with `Connection refused` (error code 111) and
> ingestion silently produces no vectors. Make Ollama listen on an address the
> Docker bridge can reach:
>
> ```bash
> sudo systemctl edit ollama
> # [Service]
> # Environment="OLLAMA_HOST=0.0.0.0:11434"
> sudo systemctl restart ollama
> ```
>
> Prefer the bridge address (`OLLAMA_HOST=172.17.0.1:11434`) over `0.0.0.0` when
> the machine is not otherwise firewalled — `0.0.0.0` exposes the model endpoint
> to your whole network. Verify reachability from inside the worker before
> relying on ingestion:
>
> ```bash
> docker compose -f docker/docker-compose.yml --env-file ~/.hermes/memory-os-compose.env -p memory-os-default exec worker \
>   python -c "import socket;s=socket.socket();s.settimeout(3);print(s.connect_ex(('host.docker.internal',11434)))"
> # → 0 = reachable; 111 = connection refused (Ollama still on 127.0.0.1)
> ```

Add to your Hermes profile `.env` (e.g. `~/.hermes/.env`):

```bash
# Required
FABRIC_DIR=/home/your-user/vault/fabric

# Required when using OpenRouter — for embeddings *and* for Icarus session
# extraction (the automatic capture)
OPENROUTER_API_KEY=sk-or-...

# Strongly recommended
ICARUS_EXTRACTION_MAX_TOKENS=4096
ICARUS_EXTRACTION_MODEL=deepseek/deepseek-v4-flash
EMBEDDING_DIMS=4096

# Local / non-OpenRouter LLM for Icarus session extraction.
# Icarus resolves its extraction endpoint in this order: ICARUS_ENDPOINT →
# DEEPSEEK_API_KEY → OPENROUTER_API_KEY. With none of them set it cannot
# extract anything, the turn is recorded as `empty_or_unavailable` in
# ~/.hermes/icarus-capture.sqlite3, and **no memory is written** — the session
# looks normal and the loss is silent. For a local model, point ICARUS_ENDPOINT
# at its OpenAI-compatible chat endpoint and name any non-empty variable in
# ICARUS_API_KEY_ENV (local endpoints ignore the key value):
# ICARUS_ENDPOINT=http://127.0.0.1:11434/v1/chat/completions
# ICARUS_API_KEY_ENV=OLLAMA_PLACEHOLDER_KEY
# ICARUS_EXTRACTION_MODEL=qwen2.5:7b-instruct
# OLLAMA_PLACEHOLDER_KEY=ollama-local
# A custom ICARUS_ENDPOINT keeps ICARUS_EXTRACTION_MODEL verbatim, including
# provider/model slugs (Together, LiteLLM, Hugging Face, and similar). Only
# the automatic DeepSeek fallback strips a leading provider/ prefix.

# Optional — Embedding backend (defaults to OpenRouter)
# EMBEDDING_API_BASE=https://openrouter.ai/api/v1
# EMBEDDING_MODEL=qwen/qwen3-embedding-8b

# Optional — automatic-capture budget: distinct entries the automatic capture
# may write per day (manual fabric_write is not counted). Reaching it stops
# automatic capture for the rest of the day; each turn is recorded as
# `budget_reached` in ~/.hermes/icarus-capture.sqlite3.
# ICARUS_MAX_DAILY_ENTRIES=12

# Optional — API key for non-OpenRouter authenticated embedding endpoints
# (vLLM with --api-key, custom hosted services). Not needed for OpenRouter
# or local unauthenticated providers.
# EMBEDDING_API_KEY=your-key-here
# EMBEDDING_REQUEST_TIMEOUT=30
# EMBEDDING_REQUEST_RETRIES=1
# EMBEDDING_TOTAL_TIMEOUT=15  # budget for one query embedding: attempts and backoff together
# ICARUS_MEMORY_DEGRADED_WARNING=⚠️ Semantic Wiki search is temporarily unavailable; this response may use incomplete context.
# ICARUS_SPARSE_QUERY_ENABLED=0  # when FastEmbed is absent in the Hermes runtime

# Optional
ICARUS_OBSIDIAN=1
ICARUS_RESULT_MAX_CHARS=500
ICARUS_TASK_MAX_CHARS=300
```

**⚠️ Use absolute paths.** The Hermes gateway runs as a systemd service — `~` is not expanded. Always use `/home/your-user/...`.

### 6. Core File Modifications

Apply the additions documented in
[setup/rulebook.md](rulebook.md) and
[modifications/soul-rulebook.md](../modifications/soul-rulebook.md):

**`~/.hermes/rulebook.md`** — apply the three amendments from
`modifications/execution-agent-protocol.md` (see `setup/rulebook.md`
for a summary). Each amendment targets a specific section of the
Execution Agent protocol — insert it after the referenced section.

- Each amendment starts with `<!-- Memory OS amendment — do not duplicate -->`.
  Before applying, check whether this marker already exists in your
  rulebook — if it does, skip that amendment.

**`SOUL.md`** — add Ground Truth level 2 (injected memory) and context
injection convention as documented in `modifications/soul-rulebook.md`.

**`~/.hermes/.env`** — set `HERMES_AGENT_NAME=hermes` (or any unique name).
This distinguishes your agent in fabric entries and enables multi-agent
handoff. Without it, all entries use the fallback `agent: "agent"` and
cross-agent features are disabled.

These modifications ensure the agent treats injected memory as more
authoritative than training knowledge, and knows where to find
persisted information without re-discovering it.

### 7. Wiki + Vault Setup

Memory OS stores its knowledge pipeline inside an Obsidian vault. The vault
path is user-specific — set it as an environment variable first:

```bash
# Set this to your Obsidian vault path
export VAULT_PATH=/home/your-user/path/to/vault
```

Create the wiki directory structure:

```bash
mkdir -p $VAULT_PATH/wiki/{raw,concepts,entities,comparisons,_meta,_archive}
```

**What goes where:**
- `raw/` — source documents to be ingested and curated
- `concepts/`, `entities/`, `comparisons/` — auto-generated by vault-curator
- `_meta/` — pipeline metadata (SCHEMA.md, indexes)
- `_archive/` — aged-out content from decay scanner

The wiki starts empty. Add source documents to `raw/` and the wiki-continuous-ingest
cronjob (step 7) will begin extracting structured pages.

**Optional — Vault Curator:** For automatic enrichment, semantic linking, and
MOC generation, install [vault-curator](https://github.com/ClaudioDrews/vault-curator)
as a separate tool. It runs independently and is not required for Memory OS
core functionality.

### 8. Maintenance Scripts

The `scripts/` directory in this repository contains the maintenance tools
that keep the memory stack healthy. `setup.sh` schedules three of them in the
user's crontab (marked "installed" below); the others are optional and are
scheduled by hand. The worker indexes past conversations by itself every
10 minutes (see "Conversation index" below), so that needs no schedule.

| Script | Schedule | Purpose |
|---|---|---|
| `wiki_continuous_ingest.py` | Hourly (installed) | Detects new/modified .md files and enqueues them to the ARQ worker |
| `decay_scanner.py` | Weekly, Sun 03:00 (installed) | Archives stale AI-generated chunks (reflections) by age and importance_score; recall skips archived chunks, and every recall resets a chunk's age. Vault files are human-written and exempt |
| `dlq_manager.py` | Every 6 hours | Reads, classifies, and reports dead letter queue failures |
| `semantic_dedup.py` | Monthly, day 1 04:00 (installed) | Reports near-duplicate pairs (cosine > 0.92) that slipped past the merge at write time; deletes nothing |
| `backfill_decay_metadata.py` | One-shot / on-demand | Populates missing metadata (created_at, importance_score) for decay scanner |
| `pre_validator.py` | On-demand | Semantic linter — queries knowledge_base before I/O actions |
| `reflection_trigger.py` | Every 5 min | Triggers micro_reflection when ARQ worker is idle |
| `bulk_wiki_ingest.py` | One-shot | Initial bulk ingestion of existing wiki content |
| `holographic-memory-backup.py` | Weekly (Mon 4am) | Dump and compress `memory_store.db` to backup directory |
| `wiki-raw-ingest-monitor.py` | Twice/week (Mon/Thu 3am) | Detects new or drifted files in `raw/` vs FTS5 index |
| `maas-heartbeat.py` | Every 6 hours | Health-check ping against Qdrant, Redis, and ARQ queue depth |

**Conversation index.** The worker reads `state.db` read-only every 10 minutes
(and when it starts), groups each user message with the replies that follow
it, redacts common secret formats and stores each exchange with dense and BM25
vectors in the Qdrant collection `<COLLECTION_NAME>_sessions`. Icarus searches
it with the query's embedding and injects matches as `[sessions]` lines marked
`semantic`, next to the keyword (FTS5) matches. An exchange is indexed once it
is closed: a later user message follows a reply in its session, or its last
message is 10 minutes old. One that settles without a reply waits for it (up to
`SESSION_INDEX_ORPHAN_TTL_SECONDS`, 7 days), so a late answer is indexed with
its question. Consecutive questions before a reply stay together when the
worker checks for edits; an edited reply replaces the stale copy, and a conversation
deleted, hidden or archived in Hermes leaves the index. Settings, in the
Compose env: `SESSION_INDEX_ENABLED` (1; 0 turns it off),
`SESSION_INDEX_SETTLE_SECONDS` (600), `SESSION_INDEX_MAX_PER_RUN` (200). In
the profile `.env`: `SESSION_SCORE_THRESHOLD` (the cosine an exchange needs
to be injected; `setup.sh` writes the value measured for the embedding model,
and the enhancer falls back to 0.40 when it is not set). Each exchange costs
one embedding call on the configured endpoint: free with a local endpoint,
billed with OpenRouter.

**Scheduling the optional scripts with Hermes cron:**

```bash
hermes cron create \
  --name "wiki-continuous-ingest" \
  --schedule "0 * * * *" \
  --script /path/to/scripts/wiki_continuous_ingest.py \
  --no-agent \
  --deliver local

hermes cron create \
  --name "decay-scanner" \
  --schedule "0 3 * * 0" \
  --script /path/to/scripts/decay_scanner.py \
  --no-agent \
  --deliver local

hermes cron create \
  --name "dlq-manager" \
  --schedule "0 */6 * * *" \
  --script /path/to/scripts/dlq_manager.py \
  --no-agent \
  --deliver local

hermes cron create \
  --name "semantic-dedup" \
  --schedule "0 3 1 * *" \
  --script /path/to/scripts/semantic_dedup.py \
  --no-agent \
  --deliver local

hermes cron create \
  --name "holographic-memory-backup" \
  --schedule "0 4 * * 1" \
  --script /path/to/scripts/holographic-memory-backup.py \
  --no-agent \
  --deliver local

hermes cron create \
  --name "wiki-raw-ingest-monitor" \
  --schedule "0 3 * * 1,4" \
  --script /path/to/scripts/wiki-raw-ingest-monitor.py \
  --no-agent \
  --deliver local

hermes cron create \
  --name "maas-heartbeat" \
  --schedule "0 */6 * * *" \
  --script /path/to/scripts/maas-heartbeat.py \
  --no-agent \
  --deliver local
```

**Before enabling decay scanner:** run `backfill_decay_metadata.py` once to
populate `created_at`, `last_accessed_at`, `importance_score`, and
`confidence_score` on existing Qdrant points. Without backfill, the decay
scanner will find zero eligible points.

**Exempting collections:** Set `DECAY_EXEMPT_PREFIXES` and
`DEDUP_EXEMPT_PREFIXES` env vars (comma-separated prefixes) to exclude
specific Qdrant collections from automated maintenance.

### 9. Gateway Restart

```bash
hermes gateway status     # running? as a service or manually?
hermes gateway restart    # only meaningful if it is installed as a service
```

If `status` says *"Running manually, not as a system service"*, `restart` starts
the gateway in the foreground and does not return — install the service once
instead, then use `restart`:

```bash
hermes gateway install    # background service (+ starts it now)
```

Changes to `.env`, `SOUL.md`, `rulebook.md`, and Icarus plugin code only take effect after restart.

### 10. Verify

Inside Hermes chat:

```
/plugins
# → Should show: icarus v0.3.0 (16 tools, 4 hooks)

fabric_brief()
# → Should show recent fabric entries (initially empty)

qdrant_search("test query")
# → Should return results from knowledge_base (if wiki has content)

fact_store(action='probe', entity='test')
# → Should return empty (no facts stored yet)
```

### 11. Disable or remove

Stop the Hermes gateway (its service, or the foreground process) before
removing anything under `~/.hermes`. Deleting `state.db` while a Hermes v1.0
gateway runs leaves Hermes unable to write (`storage_unavailable`) until the
gateway is stopped and started again.

**Disable the plugin, keep all memory** (fastest way to stop injection):

```bash
# remove "icarus" from the enabled list in ~/.hermes/config.yaml
hermes gateway restart
```

**Stop the stack, keep the data** (named volumes survive):

Run these from the **repository root** — the compose file lives in `docker/`,
so it must be named explicitly (same `-f`/`--env-file`/`-p` triple `setup.sh`
uses). `docker compose` does not search subdirectories, so a bare
`docker compose down` from the repository root fails with
`no configuration file provided: not found`.

```bash
docker compose -f docker/docker-compose.yml --env-file ~/.hermes/memory-os-compose.env -p memory-os-default down
```

**Remove the software, keep the data:**

```bash
docker compose -f docker/docker-compose.yml --env-file ~/.hermes/memory-os-compose.env -p memory-os-default down
rm -rf ~/.hermes/plugins/icarus ~/.hermes/scripts/context_enhancer.py
crontab -l | grep -v -e "# memory-os " -e "wiki_continuous_ingest.py" -e "decay_scanner.py" -e "semantic_dedup.py" | crontab -
```

`setup.sh` also changed three files of the agent's own configuration. They do
no harm once the plugin is gone, but a clean removal undoes them by hand:

- `~/.hermes/SOUL.md` (or `rulebook.md`): delete the block that starts with
  `<!-- Memory OS additions — do not duplicate -->`.
- `~/.hermes/config.yaml`: remove `icarus` from the plugins list. Hermes
  ignores a missing plugin without a warning, so a leftover entry is easy to
  miss.
- `~/.hermes/.env`: the installer appended `FABRIC_DIR`, `ICARUS_EXTRACTION_*`,
  `EMBEDDING_*`, `COLLECTION_NAME`, `LLM_BACKEND`, `OLLAMA_*`,
  `HERMES_AGENT_NAME`, `QDRANT_URL`, `REDIS_HOST`, `REDIS_PORT`,
  `REDIS_PASSWORD`, `WIKI_ROOT`, `WORKER_WIKI_ROOT` and `OPENROUTER_API_KEY`,
  each only if it was not already there. Check before deleting a line: a key
  such as `OPENROUTER_API_KEY` may be one Hermes itself uses.
- `~/.hermes/memory-os-compose.env`: the Compose environment; delete it.
- The fact provider: when no other memory provider was active, the installer
  installed Hermes' `holographic` provider and selected it. To go back to
  built-in memory only: `hermes memory off` (its facts stay in
  `memory_store.db`), and `hermes plugins remove holographic` to remove it.

The cron removal matches **both** kinds of line the installer writes (three
jobs since v0.4.0: wiki watcher, decay scanner, dedup report): the marker
comments and the scheduled commands. Matching only the marker left the hourly watcher
running against a removed stack, and a later reinstall added a second copy of
the same entry (verified on the acceptance VM: four identical watcher lines
after one install, one deactivation and one reinstall).

**Remove the data too** — this deletes what the agent remembered. Do it only
after backing up what you want to keep:

```bash
docker compose -f docker/docker-compose.yml --env-file ~/.hermes/memory-os-compose.env -p memory-os-default down -v
rm -rf ~/.hermes/vault            # wiki + fabric
rm -f  ~/.hermes/state.db ~/.hermes/memory_store.db
rm -f  ~/.hermes/icarus-capture.sqlite3   # capture ledger + daily budget
rm -f  ~/.hermes/wiki_ingest_state.json ~/.hermes/wiki_ingest_failures.json
rm -f  ~/.hermes/memory-os-session-index.json   # conversation index checkpoint
```

Those databases also hold the host agent's own session history and facts, so
delete them only if you really mean it. Qdrant vectors live in the named volume
`memory-os-default_qdrant_data`, removed by `down -v`: the wiki collection and
`<collection>_sessions`, the semantic index of past conversations.

`icarus-capture.sqlite3` is what Icarus uses to remember which turns it already
captured and how much of today's automatic budget is spent. Leaving it behind
after a data wipe means a reinstalled agent can start the day already at its cap
and silently skip captures — observed on the acceptance guest, where the ledger
still held the previous round's rows (`empty_or_unavailable` ×7, `processed` ×2)
after a full teardown and a fresh install. The ingest checkpoint and DLQ files are
the same kind of state for the wiki watcher: keep them if you want it to remember
what it already indexed, delete them for a genuinely clean slate.

## What to expect

**Day 1:** Infrastructure running. Fabric entries begin accumulating at session end. Qdrant indexing starts as wiki files are added.

**Week 1:** Context injection active. Agent references past decisions automatically. Wiki pipeline producing curated pages from raw documents.

**Month 1:** Decay scanner has aged content to evaluate. Structured facts accumulating with trust scores.

## Troubleshooting

### Qdrant collection shows 0 points
Check that `EMBEDDING_DIMS` matches the size of the existing collection. On a
mismatch the worker logs `Vector dimension error: expected dim: 4096, got 768`
(or the reverse), Qdrant answers 400 and the job fails. `setup.sh` does not
compare the two, so this happens after switching embedding models on a stack
that already has a collection: delete the collection, or set a new
`COLLECTION_NAME`, and re-ingest.

### Fabric entries are truncated
Check: `ICARUS_EXTRACTION_MAX_TOKENS=4096` in `.env` AND gateway was restarted after setting it.

### Memory tool reports "Icarus write conflict"
Icarus is writing to MEMORY.md instead of CREATIVE.md. Verify Icarus fork is installed (not upstream esaradev version).

### Context injection not working
Check: the configured embedding endpoint and its required credential are set,
`context_enhancer.py` can import, and the gateway was restarted after
`hooks.py` or embedding environment changes.

Two failure modes worth checking first, because both degrade without
stopping the turn: the hook injects a warning and the detail is in the log:

- `EMBEDDING_API_BASE` must be reachable **from the host**. `host.docker.internal`
  is a Docker-only name: inside the worker container `extra_hosts` maps it, on
  the host it does not resolve. With a local Ollama, the profile `.env` needs
  `EMBEDDING_API_BASE=http://127.0.0.1:11434/v1` (the Compose env file keeps
  `host.docker.internal`, which is correct there). Symptom:
  `[CE-ERROR] Dense embedding attempt 1/1 failed: ... Failed to resolve
  'host.docker.internal'` and `[CE-FALLBACK] ... falling back to lexical`.
- The BM25 query embedding runs as a subprocess that needs `fastembed`
  importable. If sparse embedding fails, the hook logs
  `[CE-ERROR] Embedding sparse failed: ...`, the hook injects
  `hybrid_search_unavailable`, and answers come from dense-only search —
  hybrid search never runs. Check by hand:
  `python3 -c "import fastembed"`.

### Answers do not reflect an edited wiki file
Editing a file under the wiki is detected by hash, so the watcher re-enqueues
it. Re-ingestion replaces the stored content *in place* when the similarity
search matches the same `file_path` (worker log: `Update: replaced content of
chunk ...`). If answers keep showing the previous revision, confirm the worker
was rebuilt after upgrading (`docker compose ... build worker`) and that the
file's hash really changed in `~/.hermes/wiki_ingest_state.json`.

Note: two *different* files are merged into one point only when their
normalized text is identical. Vector similarity above the dedup threshold
(0.92 by default) is not enough on its own, so documents that differ in a
single fact both remain retrievable.

### Decay scanner produces "0 archived" every week
Most likely: point payloads missing `last_accessed_at` or `importance_score` metadata. Run backfill before enabling decay.

### Multiple collections in Qdrant dashboard

The Memory OS uses the `knowledge_base` collection exclusively. Other
collections you may see (e.g., from other Hermes agent plugins or standalone
agents) are safe to coexist — Qdrant isolates each collection at the storage
and query level. Do NOT delete collections you did not create — they may
belong to other agents sharing the same Qdrant instance.

### Ingestion reports success but the collection stays at 0 points

The worker accepted the job but the embedding call failed. On a clean install
this is almost always the local-Ollama bind address: Ollama listens on
`127.0.0.1` only and the worker cannot reach it (see the warning in section 5).
Check the worker log for `Connection refused`, fix `OLLAMA_HOST`, and re-run the
watcher (`scripts/wiki_continuous_ingest.py`).

### `rm -rf ~/.hermes/vault` fails with "Permission denied" after a reinstall

The Docker daemon creates the *source* of a bind mount as `root` when the path
does not exist yet. So if you removed `~/.hermes/vault` (the "remove the data
too" step), then started the stack again, Docker re-created `vault/`,
`vault/wiki/` and `vault/fabric/` owned by `root`. The documented cleanup then
fails for your user. Either remove them with `sudo rm -rf ~/.hermes/vault`, or
re-run `bash setup.sh` (which re-creates them owned by you) before deactivating
again. Do not start the stack between "remove the data" and the next install.
