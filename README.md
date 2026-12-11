# Memory OS — Hermes Agent Memory Operating System

![Memory OS Banner](assets/banner.jpg)

> **Your agent finally stops forgetting.**  \
> Permanent memory. Local memory infrastructure. API-provider agnostic. Surgically token-efficient.

Seven memory layers. Automatic, intelligent context injection. Structured facts with trust scoring. A self-curating wiki pipeline. Semantic search across **every conversation you've had with it**.

Memory OS turns Hermes Agent into a real long-term collaborator — one that remembers your projects, your decisions, your reasoning, and brings exactly the right context back at exactly the right moment. Like talking to a colleague who was there for every session.

**Memory infrastructure runs entirely on your machine. Works with any LLM provider — OpenRouter, OpenAI, Anthropic, Ollama, or local models. No memory subscription. No vendor lock-in.**

---

## What's New in v0.4.0

**Memory OS now does what this README says — and what live sessions showed it did not.** A line-by-line review of the README against the code found promises the code did not keep; v0.4.0 keeps them. Sixteen live sessions on a disposable VM then found twelve more defects, and the retest of those fixes found two more. Twelve of the fourteen are fixed on this branch with a regression test each; the other two are limits of the fact provider and of the embedding model, and the installer now says so on install. Full record: [docs/validation/v0.4.0.summary.md](docs/validation/v0.4.0.summary.md).

- **Semantic search across your conversations.** Conversations were only searched by keyword. The worker now indexes the Hermes session history in Qdrant every 10 minutes: each user message with the replies that follow it, closed when a later user message follows a reply or 10 minutes after its last message, with secrets in known formats redacted from the text and the title. A reply that arrives after its exchange settled is indexed with its question, an edited reply replaces the stale copy, and a conversation deleted, hidden or archived in Hermes leaves the index. Recall finds a past conversation from a question worded differently, next to the keyword matches.
- **Relevance gates on every source.** An unrelated question no longer pulls Fabric entries (the v0.3.0 known limit) or wiki chunks: a Fabric entry needs the question's specific words — a common word, an instruction or format word, an adverb, a contraction, or one most entries of the fabric share, is not evidence — a stored fact needs the question's own content words in its text or tags, wiki and conversation results need a cosine threshold in every search mode, and the lexical fallback runs when Qdrant or the embedding endpoint is down. The installer writes the thresholds measured for the configured embedding model.
- **Structured facts work out of the box.** `setup.sh` installs and selects Hermes' holographic fact provider (it left Hermes core in v1.0) with automatic extraction enabled. Facts whose trust fell below 0.3 are not injected.
- **The creative block reaches the agent** on each session's first turn, even when the first message has no content words; before, nothing loaded it. It is built from Icarus' state file (`.icarus-state.json` in the Hermes home), which is also written out as `CREATIVE.md` at the end of each session — the block is not read from that file.
- **Decay, within what the documented flow writes.** The weekly decay scan and a monthly near-duplicate report are scheduled; archived chunks leave recall; recalling a chunk resets its age. The scan archives AI-generated points only: every vault page is stored as `source_type=human` and is never archived automatically, so on a documented install the weekly run lists the vault points that went stale in `logs/decay_vault_alerts.json` (under the Hermes home) for manual review instead of removing anything.
- **Install fixes.** On a machine where Hermes had not created `state.db` yet, the installer made a copy of an old Hermes schema that Hermes v1.0 refused; it now leaves Hermes' tables to Hermes and runs `hermes sessions repair` on a file that does not open cleanly (that repair path was not exercised in the tests). The worker runs as your user, so it can read `~/.hermes` whatever your UID. The installer looks for the `hermes` CLI on the PATH, in `~/.local/bin` and in the Hermes home, and ends with a failed summary when it is not on the PATH or anywhere else it looks, because Icarus, the facts provider, that repair and the gateway all need it.
- **Use a multilingual local embedding model.** `nomic-embed-text` could not tell related from unrelated Portuguese text; the local one-liner now uses `qwen3-embedding:0.6b`.

**What the live sessions found.** Twelve defects, each fixed with a regression test, and two limits that are not code:

- **Unrelated memory in the prompt.** The keyword layer over conversations and the Fabric gate now require the content words of the question in the text they point at, and the stored-facts layer got the same gate. Instruction words, adverbs, contractions and words most entries share are not evidence.
- **Secrets in the prompt.** The keyword layer redacts the title and the snippet before they leave, and injects nothing when the redaction module is missing.
- **A plugin that would not load.** An invalid number in `.env` (a decimal comma, say) no longer breaks the import and leaves the session without memory.
- **Dependencies that vanished.** Any environment sync of the Hermes plugin manager removed what the installer had put in the runtime. The plugin now declares its dependencies, the installer installs them in the environment Hermes activates and verifies them, and the sparse child of the enhancer runs on the interpreter of that environment.
- **Installer state that drifted.** Model, base URL and dimensions go to both the profile and the worker, and a re-run reports what changed; the cron job is rewritten without touching foreign lines; the `hermes` CLI is looked up in `~/.local/bin` and in the Hermes home before the run fails.
- **Creative state that never advanced.** The installed lifecycle now advances it and writes `CREATIVE.md`.
- **Capture that fed itself.** A turn that only restates the injected context writes no Fabric entry.
- **Mixed time zones.** Both session layers render `when` in UTC.
- **Two limits that are not code.** Automatic fact extraction stores nothing in a one-shot session, so the installer says so on install; the wiki threshold keeps a thin margin, so the installer warns and the record keeps the measured numbers.

**How it was tested.** Offline suite (`python scripts/test_offline.py`): 333 unittest cases under `tests/` plus the eight standalone suites, all green. First round, on a disposable Ubuntu 24.04 VM with Hermes v1.0.0 and local embeddings: sixteen live sessions, which is where the twelve defects came from. After the fixes, the branch was redeployed on the same VM and everything was re-run: the installer (26 passed, 0 failed, 1 warning), one probe per fix, the D1–D25 regression set — an archived point leaving recall, the decay scanner run the way cron runs it, a deleted conversation pruned from the index, secrets redacted from the index and from the keyword layer — and nine more live sessions on `deepseek/deepseek-v4.1-flash` (11 paid turns, US$ 0.0089 in total): durable facts stored with `fact_store` and recalled in the next session, a question answered from `[facts]`, `[fabric]`, `[qdrant]` and `[sessions]`, a negative control that injected nothing, a message with no content word that still advanced the creative state, a session with a key in it indexed with the key redacted, and a turn that only restated the injected context writing no entry. That second round is what found the two remaining gaps in the relevance gates.

**Known limits.**
- Live sessions ran on one model (`deepseek/deepseek-v4.1-flash`) with the default and the safe toolset; no other provider, model or messaging platform was run.
- Automatic fact extraction (`auto_extract`) stored no fact in the live sessions, in Portuguese or in English: a one-shot session (`hermes -z`) ends before the memory shutdown that runs extraction, and the provider has no Portuguese patterns. Facts written with the `fact_store` tool are stored and recalled (four in one session).
- Near subjects score high: with `qwen3-embedding:0.6b` a firewall question about the file server scored 0.45–0.50 against the backup conversation and its wiki page; the conversation gate (0.61) keeps the conversation out, the wiki gate (0.45) does not.
- The thresholds come from a small probe set. With `qwen3-embedding:0.6b` the conversation gate (0.61) sits between the highest unrelated hit (0.60) and the lowest related one (0.62) seen in live sessions, a thin margin; shorter conversations score lower — the release's own probe set had related pairs at 0.41–0.60 — and that gate filters them out.
- Each indexed exchange costs one embedding call: free locally, billed with OpenRouter.
- `setup.sh` does not compare `EMBEDDING_DIMS` with an existing collection: after switching embedding models Qdrant rejects every query until you delete the collection or set a new `COLLECTION_NAME`, and the enhancer prints why instead of returning nothing. A re-run does replace the thresholds with the ones measured for the new model (see the install guide).

**Credits.** The corrections in this release, both test rounds on the VM and this README were produced in a single day-long session with MiniMax Code (Mavis) running the MiniMax M4 model: reading the code, writing the regression tests, driving the disposable VM and writing down what the runs showed. Without that tooling this release would not have been possible.

---

## What's New in v0.3.1

Two contributed fixes, with tests:

- **The worker no longer crash-loops when the collection name is a Qdrant alias.** It checked the name against the list of real collections, which never includes aliases, and then tried to create a collection that already existed. It now asks Qdrant whether the name exists. Thanks to @mkadrlik (PR #40).
- **`scripts/bulk_wiki_ingest.py` uses the configured embedding backend.** It read `EMBEDDING_API_BASE`, `EMBEDDING_API_KEY` and `EMBEDDING_DIMS` nowhere, so bulk ingestion always called OpenRouter with 4096 dimensions, even when the worker used a local model. It now follows the worker's settings, and a local endpoint needs no key. Thanks to @johnkattenhorn (PR #43).

---

## What's New in v0.3.0

**Fixes from a full acceptance review: 60 commits since v0.2.0.** Every defect below was reproduced first, then fixed and re-tested, most of them on clean disposable machines through the documented install path. The full record is in [docs/CONSOLIDATION.md](docs/CONSOLIDATION.md) and [docs/validation/](docs/validation/).

- **Security.** The wiki path guard uses `Path.is_relative_to`, so a sibling path such as `/wiki-shared` no longer passes it (#26). The Redis password no longer shows in `docker inspect`. Every direct Qdrant call now sends the API key. An empty Qdrant or Redis secret no longer switches authentication on by accident.
- **Installation.** `setup.sh` works on a clean Ubuntu 24.04 without pip or sudo, and on both the older Hermes layout and Hermes v1.0 (uv and the interpreter under `~/.hermes/tools`). With no embedding key and no local endpoint it stops and says how to fix it, instead of reporting success with a worker that refuses every job. A second run keeps the worker's endpoints instead of handing it the host-only `127.0.0.1` form. Icarus is enabled on Hermes 0.21+, where user plugins are opt-in. The installer no longer hangs on `hermes gateway restart`, and it accepts a ZIP or tarball checkout. Embedding settings now reach the worker (#29), and the worker runs with the host user's UID so it can read the wiki.
- **Retrieval.** Agent queries reach hybrid search again. Before, the profile got a container-only embedding address, and BM25 query embedding failed on every documented install, so every query fell back to lexical search. Also new: local query embeddings (PR #35) and profile-aware paths (PR #37).
- **Ingestion.** An edited wiki file replaces its old content instead of being reported as a duplicate and kept stale. Two different documents are merged only when their stored text is identical, so a document that differs by a single fact stays retrievable. The duplicate check authenticates, and it fails loudly on 401/403 instead of inserting a duplicate. Checkpoints advance only after the worker confirms the job.
- **Reflection.** Verdicts are validated before use. A contradiction stays flagged until `scripts/resolve_contradiction.py` resolves it, and that command keeps an audit record. Ollama `thinking` replies and fenced JSON are handled (#38).
- **Icarus and Fabric.** Fabric recall works again. Before, any entry with tags aborted the index build, an index that skipped the summary served unlabelled lines and known duplicates, and an entry deleted from disk kept coming back; on top of that the retriever failed to load at all, so recall fell back to the most recent entries. An injected memory now carries its summary and the two body sentences that best match the question, so the value is not lost when an earlier sentence restates the request. The extraction budget defaults to 4096 tokens, so reasoning models stop cutting their JSON short. Reaching the daily capture cap is logged as `budget_reached`, not as a failure. Other fixes: quoted IDs in `fabric curate` (#20), and collapse v2, which ranks query-relevant facts above globally important ones (#23).
- **Rulebook.** The installed Pre-Action Protocol no longer makes the agent present a plan and wait for approval before every multi-step answer. `scripts/verify_soul_config.py` checks that SOUL.md has the Memory OS sections (#19).
- **Verification tools.** `setup/smoke_test.sh` and `scripts/test_ingestion.py` now pass on a correct clean install. Before, they failed on arq 0.28, on a pipefail race, on an empty new collection, and on credentials that only the installer's files held.

**How it was tested.**
- The offline suites, plus a real Redis/Qdrant/worker stack behind a local fake provider ([docs/ACCEPTANCE.md](docs/ACCEPTANCE.md)).
- On a clean disposable VM with Hermes v0.21.3: four clean installs, an idempotent second run, a reboot with data persisting, and a live Hermes session with Icarus against a real provider ([phase 6 record](docs/validation/phase6-closure.summary.md)).
- On a disposable container with Hermes v1.0.0, against this release itself: the one-command installer served from a local HTTP endpoint (no key: stops with exit 1; local embedding: 20 passed, 0 failed, 0 warnings, smoke test 9/9; second run with nothing exported, with and without the Compose env file: 9/9), and the Fabric index with tagged and deleted entries ([phase 7 record](docs/validation/phase7-release-candidate.summary.md)).
- A controlled recall comparison on that container: six synthetic values that exist only in Fabric entry bodies, one question each, in a fresh session with capture off. With memory: 6/6, both when the entry's `## Context` restates the request and when it does not. Without memory: 0/6.

**Known limits.**
- An unrelated question can still pull Fabric entries into the context, because the retriever accepts any entry with a score above zero, and the agent may quote their values back. Both unrelated probes in the comparison did.
- The one-command form was tested against a local copy of the repository, not against GitHub.
- `setup.sh` does not compare `EMBEDDING_DIMS` with an existing collection. After switching embedding models, delete the collection or set a new `COLLECTION_NAME` (see the install guide).
- With an OpenRouter key in `~/.hermes/.env`, embeddings default to a paid OpenRouter model (`qwen/qwen3-embedding-8b`); that path was not part of these tests.

---

## What's New in v0.2.0

**One-command install.** `curl -sSL https://raw.githubusercontent.com/ClaudioDrews/memory-os/main/setup.sh | bash` sets up the entire stack — Docker services, SQLite databases, Icarus plugin, environment — in one shot. The 10-step manual guide is now a fallback for troubleshooting.

**Community infrastructure.** Issue templates (bug report + feature request), PR checklist, and contributing guide. Project is ready for external contributors — and already has them.

**20+ fixes from systematic audit.** Community-driven review across setup, configuration, performance, and resilience. Highlights: provider-agnostic LLM extraction, O(1) path lookups, FTS5-powered session search, semantic dedup at scale, and idempotent database initialization.

**Installation verified on real hardware.** Smoke tests (`setup/smoke_test.sh`) and an end-to-end ingestion test (`scripts/test_ingestion.py`) ship with the repo and are meant to be run against your own stack.

---

## The problem every serious Hermes user knows

You spend hours configuring the agent, teaching it your preferences, solving hard problems together — and in the next session it acts like it's meeting you for the first time.

- Repeating context at the start of every conversation
- Losing the thread of important decisions made weeks ago
- Structured facts — your stack, your projects, your patterns — with nowhere to live
- Every memory solution you've tried is either cloud-locked or too shallow to matter

After months of hitting these walls in production, I built something that actually works.

---

## What Memory OS is

Not just another plugin. A complete **memory operating system** — 7 layers working in concert, from flat files to a vector database, with surgical context injection, a knowledge pipeline that organizes itself, **and an explicit Ground Truth hierarchy that tells the agent to actually use the injected memory**.

Designed and refined by someone who ran headfirst into every limitation of stock Hermes and every existing memory solution.

**Requirements:** Hermes Agent + Docker (Qdrant + Redis + ARQ Worker) + Python 3.11+.  
Compatible with any LLM provider Hermes supports — OpenRouter, OpenAI, Anthropic, Ollama, and more.

---

## Architecture: 7 memory layers

```
┌──────────────────────────────────────────────────────────────────┐
│  LAYER 1 · WORKSPACE                                              │
│  MEMORY.md · USER.md · CREATIVE.md                               │
│  → MEMORY.md + USER.md in the system prompt (Hermes)              │
│  → creative state injected on each session's first turn (Icarus)  │
├──────────────────────────────────────────────────────────────────┤
│  LAYER 2 · SESSIONS                                               │
│  state.db (SQLite + FTS5) + Qdrant conversation index             │
│  → Keyword and semantic search across your conversations          │
├──────────────────────────────────────────────────────────────────┤
│  LAYER 3 · STRUCTURED FACTS                                       │
│  memory_store.db (SQLite + HRR + FTS5 + trust scoring)            │
│  → Hermes' holographic provider, installed by setup.sh            │
│  → Durable facts with entity resolution; trust moves with         │
│    helpful/unhelpful feedback, low-trust facts stay out           │
├──────────────────────────────────────────────────────────────────┤
│  LAYER 4 · FABRIC (CROSS-SESSION)                                 │
│  Icarus Plugin (heavily forked)                                   │
│  → LLM-powered session extraction + multi-source injection        │
│  → 16 tools: fabric_recall, fabric_write, fabric_brief, etc.      │
├──────────────────────────────────────────────────────────────────┤
│  LAYER 5 · VECTOR DATABASE                                        │
│  Qdrant (dense cosine, 4096d default + BM25 sparse)               │
│  → 4-level fallback: hybrid → dense → lexical → SQLite            │
│  → Weekly decay scanner (scheduled by setup.sh)                   │
│  → Near-duplicates merged at write time (cosine > 0.92)           │
├──────────────────────────────────────────────────────────────────┤
│  LAYER 6 · LLM WIKI                                               │
│  Vault: concepts/ · entities/ · comparisons/                      │
│  → Curated by the separate Vault Curator (optional)               │
│  → Continuously ingested into Qdrant via wiki-continuous-ingest   │
├──────────────────────────────────────────────────────────────────┤
│  ⚡ LAYER 7 · GROUND TRUTH HIERARCHY (identity layer)              │
│  SOUL.md · rulebook.md                                             │
│  → Tells the agent that injected memory is authoritative           │
│  → Without this, layers 2-6 deliver context the agent ignores     │
└──────────────────────────────────────────────────────────────────┘
```

**How it flows:**

`pre_llm_call` → surgical recall from all four sources (Fabric + Qdrant + Sessions + Facts)

**But recall is not enough.** The agent must be explicitly instructed to treat this injected context as authoritative. That's what [Layer 7](layers/07-ground-truth.md) provides — without it, the agent rediscovers knowledge that's already in the prompt.

`post_llm_call` + `on_session_end` → automatic learning extraction and capture

Each source is gated by relevance thresholds. Per-session deduplication prevents the same context from appearing twice. A social-closer filter skips the Qdrant, session and fact searches for trivial messages. No padding. No firehose. The LLM gets exactly what it needs — nothing more.

---

## Why Layer 7 is the most important layer

Layers 1-6 ensure memory is **captured, stored, and injected**. Layer 7 ensures the injected memory is **used**.

Without the Ground Truth hierarchy:
- Qdrant points are injected but the agent calls the Qdrant API to verify them
- Fabric entries are injected but the agent runs `fabric_recall` to re-find them  
- Session history is injected but the agent runs `session_search` to re-discover it
- Facts are injected but the agent probes `fact_store` to confirm them

The result: **memory-zero behavior** despite perfect injection. Every rediscovery burns tokens, context, and time.

→ **[Read Layer 7: Ground Truth Hierarchy](layers/07-ground-truth.md)** — the critical fix.

---

## Memory OS vs. stock Hermes

| Aspect | Stock Hermes | Memory OS |
|---|---|---|
| Workspace memory | MEMORY.md + USER.md | + creative state (`.icarus-state.json`, also written to CREATIVE.md) + intelligent injection |
| Session memory | state.db + FTS5 keyword search (`session_search`) | + semantic search over past conversations + automatic injection |
| Structured facts | Optional provider (holographic), off by default | Installed and selected by setup.sh, wired into recall, gated by trust |
| Cross-session recall | Limited | Fabric fork + multi-source injection |
| Vector search | Not present | Qdrant hybrid + 4-level fallback cascade |
| Cleanup and deduplication | Not present | Decay scanner + semantic dedup + archival |
| Knowledge pipeline | Not present | Self-curating LLM Wiki |
| **Ground Truth hierarchy** | **Not present** | **Injected memory ranked as authoritative; agent must use context provided** |
| Token efficiency | — | Surgical: gated retrieval + per-session dedup + no wasted rediscovery |
| Infrastructure | — | Local memory stack (Qdrant + Redis + ARQ) + any LLM provider |

---

Try the bundled offline memory selection comparison.

Run it now, within your browser:

[![Run now](https://env.now/badges/run-now.svg)](https://env.now/bash+python/gh/ClaudioDrews/memory-os?entrypoint=scripts/collapse_eval.py)

## Why not mem0, Zep, Letta, or other providers?

They are good memory systems, and most can run locally: mem0's open-source
library works with Ollama and Qdrant and is also a Hermes memory provider,
Letta runs locally with Ollama, and Zep's local option is now its open-source
Graphiti library (Zep Community Edition is deprecated). What Memory OS adds is
the combination, built for Hermes: several memory sources recalled together on
every turn, each gated by relevance, plus a curated wiki, decay, and the
Ground Truth rules that make the agent use what was recalled.

| | Memory OS | mem0 (open source) | Zep / Graphiti | Letta |
|---|---|---|---|---|
| Runs fully on your machine | ✓ | ✓ ¹ | ✓ (Graphiti) ² | ✓ |
| No memory subscription | ✓ | ✓ | ✓ (Graphiti) | ✓ |
| Hermes memory provider | Plugin (Icarus) + holographic provider | ✓ (plugin catalog) | ✓ (community plugin) | ✗ (not in the catalog; a third-party plugin exists) |
| Recalls conversations, facts, notes and a wiki together | ✓ | ✗ | ✗ | ✗ ³ |
| Self-curating wiki | ✓ (with Vault Curator) | ✗ | ✗ | ✗ ³ |
| Decay + archival of generated memory | ✓ | Partial ⁴ | ✗ | ✗ |
| **Ground Truth hierarchy** | **✓** | **✗** | **✗** | **✗** |

¹ mem0's open-source library works out of the box with OpenAI as its LLM and
embedder; point both at Ollama to keep everything on your machine.
² Graphiti needs a graph database (Neo4j, FalkorDB or Amazon Neptune).
³ Letta has MemFS, a git-backed memory filesystem the agent edits, and
background "dreaming" that consolidates memory; neither is a wiki layer
recalled together with conversations and facts.
⁴ mem0's open-source library has memory expiration; memory decay is a
Platform (paid) feature.

Sources, checked in December 2026: [mem0 open-source configuration](https://docs.mem0.ai/open-source/configuration),
[mem0 memory expiration](https://docs.mem0.ai/platform/features/memory-expiration),
[Letta self-hosting](https://docs.letta.com/self-hosting),
[Zep FAQ](https://help.getzep.com/faq), [Graphiti](https://github.com/getzep/graphiti),
[Hermes plugin marketplace: Graphiti](https://hermes-agent.nousresearch.com/marketplace/graphiti).

---

## Included components

- **Icarus Plugin (heavily modified fork)** — bundled in `icarus/`  
  The upstream [esaradev/icarus-plugin](https://github.com/esaradev/icarus-plugin) is the base, but this fork is not upstream-compatible. Key additions: LLM-powered session extraction (replaces `text[:500]` truncation), multi-source injection (Qdrant + sessions + facts — upstream is fabric only), CREATIVE.md isolation (fixes `§` delimiter corruption from dual-writer conflict), backtick sanitization, system injection filter, and social closer detection.

- **Vault Curator v3** — [ClaudioDrews/vault-curator](https://github.com/ClaudioDrews/vault-curator)  
  Frontmatter enrichment, semantic linking, and MOC index generation for the wiki layer.

---

## Who this is for

For people who take Hermes Agent seriously.  
For people who want an agent that **actually evolves** over time — one that doesn't need the world re-explained every session.  
For people who value clean engineering, extreme efficiency, and solutions that hold up in real local production.

If you're like me — tired of amnesiac agents — Memory OS was built for you.

---

**Want to see the agent remember for real?**  
Clone it, run it, feel the difference.

→ [Quick install](setup.sh) · [Manual guide](setup/install.md) · [Layer deep-dives](layers/) · [Infrastructure docs](infrastructure/architecture.md) · [Operational skills](skills/) · [License](LICENSE)

MIT License · Built with obsession by someone who runs Hermes every single day.