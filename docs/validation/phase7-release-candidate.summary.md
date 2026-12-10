# Phase 7: release candidate v0.3.0 (redacted summary)

Date: 2026-12-10. Two rounds on a disposable Ubuntu 24.04 container with
Docker-in-Docker, an unprivileged `tester` user, Hermes v1.0.0 (2026.9.24),
a local Ollama (`nomic-embed-text`, 768 dimensions) and OpenRouter only for
the approved agent calls. Raw logs stay outside the repository.

## Round 1: candidate `2b564f8` (code identical to `5f55bc1`)

Run by another agent; summarised here because it drove the fixes below.

- **Fabric retriever loads** under the plugin package (the old top-level load
  failed with `No module named 'parsing'`). Confirmed.
- **Identical-text merge rule.** Two documents that differ in one fact
  (cosine 0.9805, threshold 0.92) were both stored; an edited file was
  replaced in place. Confirmed.
- **Body excerpt.** Recall 0/6 when the entry's `## Context` restates the
  request (that sentence tied with the value sentence and came first), 6/6
  when the value sentence was the strict best match; OFF 0/6.
- **One-command installer**, simulated with `setup.sh` served over local HTTP
  and the GitHub clone redirected to a local bare repository: clean with the
  documented local-embedding recipe; the literal one-liner without a key
  exited 0 with a broken ingestion pipeline (smoke test 7/9).
- **Further findings:** Hermes v1.0 keeps uv and its interpreter under
  `~/.hermes/tools` (Phase 3 exited 1); a second run handed the worker the
  host-only `127.0.0.1` endpoints; the removal guide missed the gateway, the
  `.env` lines, the Compose env file, the SOUL.md block and the `config.yaml`
  entry; a deleted Fabric entry kept being recalled; the SOUL.md marker was
  written twice; the guide called a dimension mismatch silent.

## Fixes

- `f67a60d`: excerpt of the two best sentences in body order; Fabric index
  stores list values as JSON (a single tagged entry used to abort the index
  build and send every recall to `read_recent`), keeps `summary` and
  `duplicate_of`, and rebuilds when the set of files or their mtimes change.
- `0cade5c`: `setup.sh` stops without an embedding provider, reads the
  Compose env file before the profile `.env`, and finds Hermes v1.0's uv and
  interpreter.
- `f6f50f4`: install guide and QUICKSTART; the SOUL.md marker is written once.

Offline suite on `f6f50f4`: 64 unittest cases plus every standalone suite,
exit 0. Each new test fails on the previous code.

## Round 2: candidate `f6f50f4`

The container was reset to a machine where Memory OS was never installed,
including removal of the round-1 symlinks that had stood in for the old
Hermes layout. The guest's Docker daemon ran with the `vfs` storage driver,
because nested overlayfs could not extract the Qdrant image.

| Round | Command | Result |
|---|---|---|
| R1 | literal one-liner, no key, nothing exported | exit 1 after 2 s: "No embedding provider"; Phase 3 found uv and the Hermes v1.0 interpreter without symlinks |
| R2 | clean machine, one-liner with the local-embedding variables | exit 0, 20 passed / 0 failed / 0 warnings; smoke test 9/9; worker `EMBEDDING_API_BASE` and `OLLAMA_BASE_URL` on `host.docker.internal`; one SOUL.md marker |
| R3 | `bash setup.sh` again, nothing exported | 20/0/0; worker endpoints unchanged; smoke test 9/9 |
| R3b | as R3, Compose env file deleted first | 20/0/0; endpoints rebuilt as `host.docker.internal` from the profile `.env`; smoke test 9/9 |

Fabric index on the real install: a tagged entry is served through the
retriever (scored) with its tags as a list and its summary; after its file
is deleted it is no longer recalled.

### Recall comparison

Same six cases, prompts, model (`deepseek/deepseek-v4.1-flash`, `-t safe`)
and scoring as round 1. Entries written by script in the shape the extractor
produced, value only in the body; capture off and session history cleared
before each probe. The OFF arm does not depend on these fixes and was reused
from round 1.

| Condition | ON | OFF | T1 (≥ 60 %) | T2 (≥ 40 pp) |
|---|---|---|---|---|
| A: `## Context` restates the request | 6/6 | 0/6 | met | met |
| B: generic `## Context` | 6/6 | 0/6 | met | met |

T5 (no project token in the answer to an unrelated question) is **not met**
in either condition: "Qual é a fórmula da área de um círculo?" received two
Fabric entries and the answer named their values. The retriever accepts any
score above zero.

Spend: 14 agent calls, US$ 0.0058 by Hermes' own estimate. The key's usage
counter moved by US$ 0.0079 over the same window, which includes other use
of the same key.

## Not verified

- The literal command against GitHub.
- The one-liner with an OpenRouter key present (paid embeddings).
- Capture by an agent with a write tool in round 2.
- Hermes versions other than v0.21.3 (phase 6) and v1.0.0.
