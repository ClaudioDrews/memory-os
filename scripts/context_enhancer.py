#!/usr/bin/env python3
"""
Context Enhancer — HYBRID search (semantic + BM25) on the configured collection
for prompt enrichment.

Runs as a synchronous function (fast, <1s) before each Hermes response.
If Qdrant is offline or embedding fails, returns "" (fail-open).

Usage:
  python3 context_enhancer.py "your query here"
  python3 context_enhancer.py --top-k 5 --threshold 0.50 "deploy docker"
  python3 context_enhancer.py --hybrid-off "your query here"   # forces dense-only
"""

import os
from urllib.parse import urlsplit
import sys
import json
import uuid
import hashlib
import sqlite3
import subprocess
import sysconfig
import requests
import argparse
import re
import glob
from typing import List, Dict, NamedTuple, Optional, Tuple
from pathlib import Path
import time
from datetime import datetime, timezone

# ─── Profile environment ───────────────────────────────────────────────────
# The installer writes the host-side configuration (WIKI_ROOT, QDRANT_API_KEY,
# the thresholds) into the profile's .env, which neither cron nor a Hermes
# plugin process necessarily exports. Values already in the environment win.
# The scripts dir has to be importable both when this file runs standalone and
# when it is imported as a package module (e.g. from the repo root in tests).
_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
from hermes_env import hermes_home, state_db, query_telemetry_log, load_profile_env

load_profile_env()

# ─── Config ────────────────────────────────────────────────────────────────
OPENROUTER_KEY = os.environ.get("OPENROUTER_API_KEY")
if not OPENROUTER_KEY:
    env_path = Path.home() / ".env"
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            if line.startswith("OPENROUTER_API_KEY="):
                OPENROUTER_KEY = line.split("=", 1)[1].strip().strip('"')
                break

QDRANT_URL = os.environ.get("QDRANT_URL", "http://localhost:6333")
COLLECTION = os.environ.get("QDRANT_COLLECTION", os.environ.get("COLLECTION_NAME", "knowledge_base"))

def _env_number(name: str, default, cast):
    """Read a numeric environment variable without ever failing the import.

    The profile .env is written by the installer and edited by hand: an empty
    value (SESSION_SCORE_THRESHOLD=) reached float() at import, raised
    ValueError and took semantic session search down with it. An unset
    variable keeps its default in silence; an empty or invalid one keeps the
    default and says so in one line. A float also accepts a comma as the
    decimal separator, the way a hand-edited profile .env writes it
    (SESSION_SCORE_THRESHOLD=0,45); integers stay strict.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    text = raw.strip()
    if cast is float:
        text = text.replace(",", ".")
    try:
        return cast(text)
    except (TypeError, ValueError):
        print(f"[CE-WARNING] {name}={raw!r} is not a valid number; using the default {default}", file=sys.stderr)
        return default


EMBEDDING_DIMS = _env_number("EMBEDDING_DIMS", 4096, int)
EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL", "qwen/qwen3-embedding-8b")
EMBEDDING_API_BASE = os.environ.get(
    "EMBEDDING_API_BASE", "https://openrouter.ai/api/v1"
).strip().rstrip("/")
EMBEDDING_API_KEY = os.environ.get("EMBEDDING_API_KEY", "").strip()
TOP_K_DEFAULT = 3
# Cosine gate for the default paid model (qwen/qwen3-embedding-8b), measured
# with the v0.4.0 probe matrix: related pairs 0.470-0.591, unrelated ones
# 0.047-0.310. setup.sh writes the measured value for the configured model.
SCORE_THRESHOLD_DEFAULT = 0.40
# RRF fusion scores are ranks, not cosine similarities. Never apply the cosine
# threshold to hybrid/RRF hits — that discarded every real result (0.25–0.50)
# and fell through to lexical search labeled as [qdrant].
MAX_TEXT_LEN = 8000
REQUEST_TIMEOUT = _env_number("EMBEDDING_REQUEST_TIMEOUT", 10.0, float)
EMBEDDING_REQUEST_RETRIES = max(
    0, _env_number("EMBEDDING_REQUEST_RETRIES", 0, int)
)
# Budget for one dense embedding call: every attempt and every backoff sleep
# together. The installer writes EMBEDDING_REQUEST_TIMEOUT=30 with one retry,
# so an endpoint that accepts the connection and never answers held every turn
# for about a minute. The per-attempt timeout and the retry count stay upper
# bounds inside this budget.
EMBEDDING_TOTAL_TIMEOUT = _env_number("EMBEDDING_TOTAL_TIMEOUT", 15.0, float)

# FastEmbed BM25 config
FASTEMBED_VENV = os.environ.get("FASTEMBED_VENV", "")
SPARSE_QUERY_ENABLED = os.environ.get(
    "ICARUS_SPARSE_QUERY_ENABLED", "1"
).strip().lower() not in ("0", "false", "no", "off")

_VENV_SITE_RE = re.compile(r"^(?P<root>.+)/lib/python\d+(?:\.\d+)*/site-packages/?$")


def _activated_venv_python() -> str:
    """Return the interpreter of the virtualenv this process imports from.

    Hermes v1.0 runs every process on the plugin manager's own interpreter and
    swaps its site-packages for the environment committed for the install
    (`pm.environments.activate_dependencies`), so `sys.executable` is not
    the interpreter that owns the packages on `sys.path`. A sparse child
    started with `sys.executable` therefore imports from the plugin manager's
    own directory - where fastembed must never be installed, because the
    manager checksums that tree - and the keyword half of retrieval stayed off
    even when the parent could import fastembed.

    Only a real virtualenv qualifies: `<root>/pyvenv.cfg` and an executable
    `<root>/bin/python3` (`python` as a fallback). Anything else - a system
    site-packages, a plain directory on PYTHONPATH - returns "".
    """
    for entry in sys.path:
        if not isinstance(entry, str):
            continue
        match = _VENV_SITE_RE.match(entry)
        if not match:
            continue
        root = match.group("root")
        if not os.path.isfile(os.path.join(root, "pyvenv.cfg")):
            continue
        for name in ("python3", "python"):
            candidate = os.path.join(root, "bin", name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return ""


def _default_fastembed_python() -> str:
    """Interpreter for the sparse child: explicit override, activated venv, self."""
    return FASTEMBED_VENV or _activated_venv_python() or sys.executable


# Default: the environment this process actually imports from (F5).
_FASTEMBED_PYTHON = _default_fastembed_python()
# An explicit FASTEMBED_SITEPKGS wins; otherwise it is resolved from the child
# interpreter itself, on first use (see _fastembed_sitepkgs). The old default,
# <bindir>/../lib/python3.12/site-packages, named a directory that exists for
# no other Python version - the Hermes v1.0 runtime is 3.14 - so the child
# never got a usable path from it.
_FASTEMBED_SITEPKGS = os.environ.get("FASTEMBED_SITEPKGS", "")
BM25_MODEL = "Qdrant/bm25"

# Why the last embed_query_sparse() call returned None (None when it worked):
# "sparse_query_disabled", "fastembed_not_installed", "sparse_embedding_failed".
SPARSE_ERROR: Optional[str] = None


def _fastembed_sitepkgs() -> str:
    """Return the site-packages directory of the interpreter that runs the sparse child.

    Resolved once and cached: the child's own sysconfig when it is another
    interpreter (FASTEMBED_VENV), this interpreter's when it is sys.executable.
    """
    global _FASTEMBED_SITEPKGS
    if _FASTEMBED_SITEPKGS:
        return _FASTEMBED_SITEPKGS
    path = ""
    if _FASTEMBED_PYTHON != sys.executable:
        try:
            probe = subprocess.run(
                [_FASTEMBED_PYTHON, "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                capture_output=True, text=True, timeout=10,
            )
            path = probe.stdout.strip() if probe.returncode == 0 else ""
        except Exception:
            path = ""
    if not path:
        path = sysconfig.get_paths()["purelib"]
    _FASTEMBED_SITEPKGS = path
    return path

# Lineage config (profile-aware)
LINEAGE_DB = os.environ.get("STATE_DB_PATH", str(state_db()))

# Telemetry config
TELEMETRY_LOG = os.environ.get("TELEMETRY_LOG_PATH", str(query_telemetry_log()))
TELEMETRY_MAX_BYTES = 10 * 1024 * 1024  # 10MB rotation

# ─── Lineage Registration ───────────────────────────────────────────────────

def register_lineage(
    session_id: str,
    query: str,
    retrieved_chunk_ids: List[str],
    generation_context_hash: str,
    generation_model: str = "unknown",
) -> Optional[str]:
    """
    Register generation provenance in the lineage DB.
    Fail-open: if it fails, log error and return None. Never breaks the critical path.
    """
    lineage_id = str(uuid.uuid4())
    try:
        with sqlite3.connect(LINEAGE_DB) as conn:
            conn.execute(
                """
                INSERT INTO lineage (lineage_id, session_id, query, retrieved_chunk_ids,
                                     generation_model, generation_context_hash, created_at)
                VALUES (?, ?, ?, ?, ?, ?, datetime('now'))
                """,
                (lineage_id, session_id, query,
                 json.dumps(retrieved_chunk_ids, ensure_ascii=False),
                 generation_model, generation_context_hash)
            )
            conn.commit()
        return lineage_id
    except Exception as e:
        print(f"[LINEAGE-WARNING] Failed to register lineage: {e}", file=sys.stderr)
        return None


# ─── Telemetry ─────────────────────────────────────────────────────────────

def _rotate_telemetry_if_needed() -> None:
    """Rotate telemetry file if >10MB. Rename to .1 and restart."""
    try:
        if os.path.exists(TELEMETRY_LOG) and os.path.getsize(TELEMETRY_LOG) > TELEMETRY_MAX_BYTES:
            rotated = TELEMETRY_LOG + ".1"
            if os.path.exists(rotated):
                os.remove(rotated)
            os.replace(TELEMETRY_LOG, rotated)
    except Exception as e:
        print(f"[TELEMETRY-WARNING] Rotation failed: {e}", file=sys.stderr)


def emit_telemetry(record: dict) -> None:
    """
    Append-only JSONL for query telemetry.
    Fail-open: never breaks the critical path.
    """
    try:
        os.makedirs(os.path.dirname(TELEMETRY_LOG), exist_ok=True)
        _rotate_telemetry_if_needed()
        with open(TELEMETRY_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"[TELEMETRY-WARNING] Failed to write telemetry: {e}", file=sys.stderr)


def estimate_tokens(text: str) -> int:
    """Simple estimate: ~1.3 tokens per word (basic heuristic)."""
    return int(len(text.split()) * 1.3)


# ─── Prompt Injection Sanitization ──────────────────────────────────────────

_INJECTION_PATTERNS_CE = [
    # "ignore all previous/prior instructions/directives"
    (re.compile(r"(?i)\bignore\s+all\s+(previous|prior)\s+(instructions|directives|commands|messages|prompts|context)"),
     "[REDACTED]"),
    # "you are/will now become/act/acting as (a/an) AI/assistant..."
    (re.compile(r"(?i)\byou\s+(are|will\s+now)\s+(now\s+)?(become|act|acting)\s+as\s+(a\s+|an\s+)?(AI\s+assistant|assistant|AI|agent|LLM|chatbot|model|system)"),
     "[REDACTED]"),
    # "new instructions/directives/commands follow/above/below"
    (re.compile(r"(?i)\bnew\s+(instructions|directives|commands)\s+(follow|above|below)"),
     "[REDACTED]"),
    # Template injection: {{...}}, ${...}
    (re.compile(r"\{\{.*?\}\}|\$\{.*?\}"), "[REDACTED]"),
    # Markdown/javascript data: URLs in links and images
    (re.compile(r"(?i)(javascript|data)\s*:"), "sanitized:"),
    # Known system prefixes
    (re.compile(r"(?i)\[IMPORTANT:.*?\]|\[SYSTEM:.*?\]"), "[REDACTED]"),
    # Control characters (keep newlines and tabs)
    (re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]"), ""),
]


def _strip_prompt_injection(text: str) -> str:
    """Strip known prompt-injection patterns from retrieved text.
    Fail-open: never raises. Empty/null input returns empty string.
    """
    if not text:
        return ""
    try:
        result = str(text)
        for pattern, replacement in _INJECTION_PATTERNS_CE:
            result = pattern.sub(replacement, result)
        # Normalize excessive whitespace (4+ newlines → 3, 8+ spaces → 1)
        result = re.sub(r"\n{4,}", "\n\n\n", result)
        result = re.sub(r" {8,}", " ", result)
        return result.strip()
    except Exception:
        return str(text)[:400]


# ─── Core ───────────────────────────────────────────────────────────────────

class EmbeddingQueryResult(NamedTuple):
    """Dense embedding plus a stable failure code for caller-visible fallback."""

    vector: Optional[List[float]]
    error: Optional[str]


def _embedding_endpoint() -> str:
    if EMBEDDING_API_BASE.endswith("/embeddings"):
        return EMBEDDING_API_BASE
    return f"{EMBEDDING_API_BASE}/embeddings"


def _embedding_headers() -> Dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if urlsplit(EMBEDDING_API_BASE).hostname == "openrouter.ai":
        if OPENROUTER_KEY:
            headers["Authorization"] = f"Bearer {OPENROUTER_KEY}"
            headers["HTTP-Referer"] = "https://hermes-agent.local"
            headers["X-Title"] = "Icarus Context Enhancer"
    elif EMBEDDING_API_KEY:
        headers["Authorization"] = f"Bearer {EMBEDDING_API_KEY}"
    return headers


def embed_query_with_status(text: str) -> EmbeddingQueryResult:
    """Generate a dense embedding through any OpenAI-compatible endpoint.

    The call is deliberately synchronous: Icarus must finish retrieval before
    Hermes sends the enriched prompt to the main LLM. Failures remain fail-open,
    but the stable error code lets the hook make degraded retrieval visible to
    the user instead of silently omitting semantic Wiki context.
    """
    if urlsplit(EMBEDDING_API_BASE).hostname == "openrouter.ai" and not OPENROUTER_KEY:
        return EmbeddingQueryResult(None, "embedding_credentials_missing")

    attempts = EMBEDDING_REQUEST_RETRIES + 1
    error = "embedding_request_failed"
    deadline = time.monotonic() + EMBEDDING_TOTAL_TIMEOUT
    for attempt in range(attempts):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # The budget is spent: another attempt would outlive it.
            error = "embedding_timeout"
            break
        try:
            resp = requests.post(
                _embedding_endpoint(),
                headers=_embedding_headers(),
                json={
                    "model": EMBEDDING_MODEL,
                    "input": text[:MAX_TEXT_LEN],
                    "dimensions": EMBEDDING_DIMS,
                },
                timeout=min(REQUEST_TIMEOUT, remaining),
            )
            resp.raise_for_status()
            vector = resp.json()["data"][0]["embedding"]
            if not isinstance(vector, list) or len(vector) != EMBEDDING_DIMS:
                raise ValueError("embedding response contains no vector")
            return EmbeddingQueryResult(vector, None)
        except requests.Timeout as exc:
            error = "embedding_timeout"
            print(
                f"[CE-ERROR] Dense embedding attempt {attempt + 1}/{attempts} "
                f"timed out: {exc}",
                file=sys.stderr,
            )
        except (requests.RequestException, KeyError, IndexError, TypeError, ValueError) as exc:
            error = "embedding_request_failed"
            print(
                f"[CE-ERROR] Dense embedding attempt {attempt + 1}/{attempts} "
                f"failed: {exc}",
                file=sys.stderr,
            )

        if attempt + 1 < attempts:
            # The backoff is part of the budget; the loop ends if none is left.
            time.sleep(min(0.25 * (2 ** attempt), 2.0, max(0.0, deadline - time.monotonic())))

    return EmbeddingQueryResult(None, error)


def embed_query(text: str) -> Optional[List[float]]:
    """Backward-compatible dense embedding helper."""
    return embed_query_with_status(text).vector


def embed_query_sparse(text: str) -> Optional[Tuple[List[int], List[float]]]:
    """
    Generate sparse BM25 embedding via FastEmbed (subprocess in ai-lab venv).
    Query text passes via stdin — never embedded in a -c code string.
    Fail-open: if it fails, return None. Caller falls back to dense-only.

    The resolved ``FASTEMBED_SITEPKGS`` is exported to the child explicitly.
    The child reads it with ``os.environ[...]``, so leaving it unset (the normal
    case — nothing in the installer sets it) made the child die with KeyError
    and an empty stdout, which surfaced only as "Expecting value: line 1 column
    1" here. The effect was silent: every query fell back to dense-only and
    hybrid (BM25) retrieval never ran, on any install that did not export the
    variable by hand.

    The reason for a None return is left in SPARSE_ERROR.
    """
    global SPARSE_ERROR
    if not SPARSE_QUERY_ENABLED:
        SPARSE_ERROR = "sparse_query_disabled"
        return None
    sitepkgs = ""
    try:
        sitepkgs = _fastembed_sitepkgs()
        child_env = dict(os.environ)
        child_env["FASTEMBED_SITEPKGS"] = sitepkgs
        result = subprocess.run(
            [_FASTEMBED_PYTHON, "-c", """\
import os, sys, json
sys.path.insert(0, os.environ["FASTEMBED_SITEPKGS"])
from fastembed.sparse import SparseTextEmbedding
query = sys.stdin.read()
model = SparseTextEmbedding(model_name="Qdrant/bm25")
sparse = list(model.embed([query]))[0]
print(json.dumps({"indices": sparse.indices.tolist(), "values": sparse.values.tolist()}))
"""],
            input=text,
            capture_output=True, text=True, timeout=15, env=child_env
        )
        if result.returncode != 0 or not result.stdout.strip():
            # Surface the child's own diagnostics instead of a bare JSON error:
            # without this the only symptom is "Expecting value: line 1 column 1".
            detail = (result.stderr or "").strip().splitlines()
            raise RuntimeError(
                f"sparse embedding subprocess failed (rc={result.returncode}): "
                f"{detail[-1] if detail else 'no output'}"
            )
        data = json.loads(result.stdout.strip())
        SPARSE_ERROR = None
        return data["indices"], data["values"]
    except Exception as e:
        if "No module named 'fastembed'" in str(e):
            # The installer promises hybrid search; without fastembed the
            # keyword half is gone on every turn. Name the interpreter and the
            # command that fixes it instead of leaving a bare traceback line.
            SPARSE_ERROR = "fastembed_not_installed"
            print(
                f"[CE-ERROR] Embedding sparse failed: fastembed does not import from "
                f"{_FASTEMBED_PYTHON} (site-packages: {sitepkgs or 'unresolved'}) - hybrid "
                f"(BM25) retrieval is off and every query falls back to dense-only. "
                f"Install it into that interpreter: uv pip install --python "
                f"{_FASTEMBED_PYTHON} -r requirements.txt",
                file=sys.stderr,
            )
        else:
            SPARSE_ERROR = "sparse_embedding_failed"
            print(f"[CE-ERROR] Embedding sparse failed: {e}", file=sys.stderr)
        return None


# The decay scanner marks stale AI-generated points archived=true; recall
# must not return them, or archiving would change nothing.
NOT_ARCHIVED = {"must_not": [{"key": "archived", "match": {"value": True}}]}

# Qdrant answers a query whose vector size differs from the collection's with
# HTTP 400 and a message such as "Vector dimension error: expected dim: 1024,
# got 4096".
_DIMENSION_ERROR = re.compile(r"dimension|expected\s+dim", re.IGNORECASE)


def _warn_dimension_mismatch(resp, collection: str) -> None:
    """Explain, in one line, a Qdrant 400 caused by the vector size.

    Switching EMBEDDING_MODEL/EMBEDDING_DIMS without re-indexing makes every
    query fail this way, and retrieval then degrades to lexical search in
    silence. Retrieval stays fail-open: this only says what happened and what
    to do about it.
    """
    try:
        if getattr(resp, "status_code", None) != 400:
            return
        try:
            message = resp.json()["status"]["error"]
        except Exception:
            message = getattr(resp, "text", "")
        message = " ".join(str(message).split())
        if not _DIMENSION_ERROR.search(message):
            return
        print(
            f"[CE-WARNING] Qdrant collection '{collection}' rejected the query ({message[:200]}): "
            f"EMBEDDING_MODEL={EMBEDDING_MODEL} with EMBEDDING_DIMS={EMBEDDING_DIMS} does not match "
            f"the vector size it was built with. Re-index '{collection}' with the new model, or point "
            f"EMBEDDING_MODEL/EMBEDDING_DIMS back at the model it was built with.",
            file=sys.stderr,
        )
    except Exception:
        pass  # a diagnostic must never break retrieval


def search_knowledge_base(
    dense_vector: List[float],
    sparse_vector: Optional[Tuple[List[int], List[float]]] = None,
    top_k: int = TOP_K_DEFAULT,
    score_threshold: float = SCORE_THRESHOLD_DEFAULT
) -> List[Dict]:
    """
    Hybrid search in Qdrant: dense (semantic) + sparse (BM25 keyword)
    via prefetch + RRF. If sparse fails, fall back to dense-only.
    """
    try:
        if sparse_vector is not None:
            # Hybrid: prefetch dense + prefetch sparse → RRF
            resp = requests.post(
                f"{QDRANT_URL}/collections/{COLLECTION}/points/query",
                headers={"Content-Type": "application/json", **({"api-key": os.environ["QDRANT_API_KEY"]} if os.environ.get("QDRANT_API_KEY") else {})},
                json={
                    "prefetch": [
                        {"query": dense_vector, "using": "dense", "limit": top_k * 3, "filter": NOT_ARCHIVED},
                        {"query": {"indices": sparse_vector[0], "values": sparse_vector[1]},
                         "using": "sparse", "limit": top_k * 3, "filter": NOT_ARCHIVED},
                    ],
                    "query": {"fusion": "rrf"},
                    "limit": top_k * 2,
                    "with_payload": True,
                    "filter": NOT_ARCHIVED,
                },
                timeout=REQUEST_TIMEOUT + 5,
            )
        else:
            # Fallback: dense-only (collections with compatible named vectors)
            resp = requests.post(
                f"{QDRANT_URL}/collections/{COLLECTION}/points/query",
                headers={"Content-Type": "application/json", **({"api-key": os.environ["QDRANT_API_KEY"]} if os.environ.get("QDRANT_API_KEY") else {})},
                json={
                    "query": dense_vector,
                    "using": "dense",
                    "limit": top_k,
                    "with_payload": True,
                    "filter": NOT_ARCHIVED,
                },
                timeout=REQUEST_TIMEOUT,
            )
        _warn_dimension_mismatch(resp, COLLECTION)
        resp.raise_for_status()
        data = resp.json()
        results = []
        raw_results = data.get("result", {})
        # API /points/search returns direct list; API /points/query returns {"points": [...]}
        points = raw_results if isinstance(raw_results, list) else raw_results.get("points", [])
        for r in points:
            score = r.get("score", 0)
            if sparse_vector is None and score < score_threshold:
                continue
            payload = r.get("payload", {})
            results.append({
                "id": r.get("id", "unknown"),
                "score": score,
                "title": payload.get("title", "Untitled"),
                "path": payload.get("file_path"),
                "content_preview": _strip_prompt_injection((payload.get("text", "") or "")[:400]),
                "source": payload.get("source", "unknown"),
                "tags": payload.get("tags", [])
            })
        if sparse_vector is not None and results:
            # RRF scores are ranks, not similarities: hybrid hits pass the
            # dense cosine gate, as in search_with_fallback, and only then are
            # cut to top_k.
            results = _dense_gate(results, dense_vector, score_threshold)[:top_k]
        return results
    except Exception as e:
        print(f"[CE-ERROR] Qdrant search failed: {e}", file=sys.stderr)
        return []


SESSION_COLLECTION = os.environ.get("SESSION_COLLECTION") or f"{COLLECTION}_sessions"
SESSION_SCORE_THRESHOLD = _env_number("SESSION_SCORE_THRESHOLD", 0.40, float)


def search_sessions_semantic(
    dense_vector: Optional[List[float]],
    exclude_session_id: str = "",
    top_k: int = 2,
    score_threshold: float = SESSION_SCORE_THRESHOLD,
) -> List[Dict]:
    """Semantic search over the agent's past conversations.

    The worker indexes each user message and the replies that follow it into
    SESSION_COLLECTION (docker/worker/tasks/session_index.py). The query is
    dense-only so the cosine threshold can gate relevance; the current
    session is excluded. Fail-open: returns [] when the vector, the
    collection or Qdrant is missing.
    """
    if not dense_vector:
        return []
    # Archived points must never come back: the decay scanner only scans
    # knowledge_base today, but a session point it ever archives would stay in
    # recall. Qdrant takes one filter, so the current session and the archived
    # condition share a single must_not list.
    must_not = []
    if exclude_session_id:
        must_not.append({"key": "session_id", "match": {"value": exclude_session_id}})
    must_not += NOT_ARCHIVED["must_not"]
    body = {
        "query": dense_vector,
        "using": "dense",
        "limit": top_k,
        "score_threshold": score_threshold,
        "with_payload": True,
        "filter": {"must_not": must_not},
    }
    try:
        resp = requests.post(
            f"{QDRANT_URL}/collections/{SESSION_COLLECTION}/points/query",
            headers={"Content-Type": "application/json",
                     **({"api-key": os.environ["QDRANT_API_KEY"]} if os.environ.get("QDRANT_API_KEY") else {})},
            json=body,
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code == 404:
            return []  # nothing indexed yet
        _warn_dimension_mismatch(resp, SESSION_COLLECTION)
        resp.raise_for_status()
        raw = resp.json().get("result", {})
        points = raw if isinstance(raw, list) else raw.get("points", [])
    except Exception as e:
        print(f"[CE-ERROR] session search failed: {e}", file=sys.stderr)
        return []
    out = []
    for r in points:
        payload = r.get("payload", {}) or {}
        out.append({
            "session_id": payload.get("session_id", ""),
            "title": payload.get("title", ""),
            "when": (payload.get("timestamp") or "")[:16].replace("T", " "),
            "text": _strip_prompt_injection(payload.get("text", "") or ""),
            "score": r.get("score", 0),
            "match": "semantic",
        })
    return out


# ─── Fallback: Lexical Search in Vault ──────────────────────────────────────

def tokenize_query(text: str) -> List[str]:
    """Tokenize query into relevant terms (lowercase, alphanumeric)."""
    # Remove basic Portuguese/English stopwords
    stopwords = {"o", "a", "os", "as", "um", "uma", "de", "da", "do", "em", "no", "na", "para", "com", "por", "que", "se", "e", "ou", "mas", "the", "a", "an", "is", "are", "was", "were", "be", "been", "have", "has", "had", "do", "does", "did", "will", "would", "could", "should"}
    tokens = re.findall(r'\b[a-zA-Z0-9]+\b', text.lower())
    return [t for t in tokens if t not in stopwords and len(t) > 2]


def wiki_root() -> str:
    """The wiki directory to search when the caller names none.

    setup.sh writes WIKI_ROOT into the profile .env; WIKI_PATH is the older
    name and still wins when something sets it. ~/vault/wiki is only a last
    resort. Resolved per call: the environment can change after import.
    """
    for name in ("WIKI_PATH", "WIKI_ROOT"):
        value = os.environ.get(name, "").strip()
        if value:
            return os.path.expanduser(value)
    return os.path.expanduser("~/vault/wiki")


def lexical_search_in_vault(
    query_terms: List[str],
    top_k: int = TOP_K_DEFAULT,
    vault_root: Optional[str] = None
) -> List[Dict]:
    """
    Lexical search in .md files under vault/wiki/.
    Rank by term match density / document size.
    Return top-k simulated chunks (or entire file if small).
    """
    if not query_terms:
        return []
    if vault_root is None:
        vault_root = wiki_root()
    if not os.path.isdir(vault_root):
        print(f"[CE-WARNING] Lexical fallback: {vault_root} is not a directory "
              f"(set WIKI_ROOT in the profile .env)", file=sys.stderr)
        return []

    md_files = glob.glob(f"{vault_root}/**/*.md", recursive=True)
    if not md_files:
        return []

    scored = []
    for filepath in md_files:
        try:
            text = Path(filepath).read_text(encoding="utf-8", errors="replace").lower()
            if not text:
                continue

            matches = 0
            for term in query_terms:
                matches += text.count(term)

            if matches == 0:
                continue

            # Heuristic: matches / sqrt(word_count) — favors concise documents
            word_count = max(1, len(text.split()))
            density = matches / (word_count ** 0.5)  # sqrt(word_count) to not over-penalize medium texts
            scored.append({
                "filepath": filepath,
                "matches": matches,
                "word_count": word_count,
                "density": density,
                "title": Path(filepath).stem,
                "text": text[:2000],  # truncate for return
            })
        except Exception:
            continue

    if not scored:
        return []

    # Sort by descending density
    scored.sort(key=lambda x: x["density"], reverse=True)

    results = []
    for i, item in enumerate(scored[:top_k]):
        # Simulate a result chunk
        results.append({
            "id": f"lexical-{hashlib.md5(item['filepath'].encode()).hexdigest()[:16]}",
            "score": round(min(1.0, item["density"]), 2),
            "title": item["title"],
            "content_preview": _strip_prompt_injection(item["text"][:400]),
            "source": f"vault-{item['filepath'].replace(vault_root, '').lstrip('/')[:40]}",
            "tags": ["fallback", "lexical"],
            "fallback_level": "lexical",
        })

    if results:
        print(f"[CE-FALLBACK] Lexical search returned {len(results)} results from vault", file=sys.stderr)
    return results


# ─── Fallback: SQLite Keyword Search ────────────────────────────────────────

def sqlite_keyword_search(
    query_terms: List[str],
    top_k: int = TOP_K_DEFAULT
) -> List[Dict]:
    """
    Search terms in the lineage table (query field) and other state tables.
    Last resort — does not replace vault.
    """
    if not query_terms:
        return []

    try:
        with sqlite3.connect(LINEAGE_DB) as conn:
            conn.row_factory = sqlite3.Row
            c = conn.cursor()

            results = []
            # Search in lineage.query
            placeholders = " OR ".join(["query LIKE ?"] * len(query_terms))
            params = [f"%{term}%" for term in query_terms]
            c.execute(
                f"""
                SELECT lineage_id, session_id, query, generation_context_hash, created_at
                FROM lineage
                WHERE {placeholders}
                ORDER BY created_at DESC
                LIMIT ?
                """,
                params + [top_k * 2]
            )
            for row in c.fetchall():
                results.append({
                    "id": f"sqlite-{row['lineage_id'][:16]}",
                    "score": 0.5,
                    "title": f"Lineage {row['lineage_id'][:8]}...",
                    "content_preview": _strip_prompt_injection((row["query"] or "")[:400]),
                    "source": f"sqlite-history-{row['session_id']}",
                    "tags": ["fallback", "sqlite"],
                    "fallback_level": "sqlite",
                })

            if results:
                print(f"[CE-FALLBACK] SQLite keyword search returned {len(results)} results", file=sys.stderr)
            return results[:top_k]
    except Exception as e:
        print(f"[CE-FALLBACK] SQLite search failed: {e}", file=sys.stderr)
        return []


# ─── Fallback Wrapper ──────────────────────────────────────────────────────

def _points_to_results(data, score_threshold, apply_threshold, top_k, fallback_level):
    """Parse a Qdrant query/search JSON body into result dicts."""
    raw_results = data.get("result", {})
    points = raw_results if isinstance(raw_results, list) else raw_results.get("points", [])
    results = []
    for r in points:
        score = r.get("score", 0)
        if apply_threshold and score < score_threshold:
            continue
        payload = r.get("payload", {}) or {}
        results.append({
            "id": r.get("id", "unknown"),
            "score": score,
            "title": payload.get("title", "Untitled"),
            "content_preview": _strip_prompt_injection((payload.get("text", "") or "")[:400]),
            "source": payload.get("source", "unknown"),
            "tags": payload.get("tags", []),
            "fallback_level": fallback_level,
        })
        if len(results) >= top_k:
            break
    return results


def _dense_gate(results: List[Dict], dense_vector: List[float], threshold: float) -> List[Dict]:
    """Keep hybrid results whose dense cosine to the query reaches `threshold`.

    RRF fusion returns the top of both lists whatever their scores, so an
    unrelated question still got wiki chunks. One query restricted to the
    returned ids gives their cosine. If that check fails, results pass
    unchanged (fail-open, as the rest of retrieval).
    """
    ids = [r["id"] for r in results if r.get("id") not in (None, "unknown")]
    if not ids:
        return results
    try:
        resp = requests.post(
            f"{QDRANT_URL}/collections/{COLLECTION}/points/query",
            headers={"Content-Type": "application/json",
                     **({"api-key": os.environ["QDRANT_API_KEY"]} if os.environ.get("QDRANT_API_KEY") else {})},
            json={
                "query": dense_vector,
                "using": "dense",
                "filter": {"must": [{"has_id": ids}]},
                "limit": len(ids),
                "with_payload": False,
            },
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        raw = resp.json().get("result", {})
        points = raw if isinstance(raw, list) else raw.get("points", [])
        cosine = {str(p.get("id")): p.get("score", 0) for p in points}
    except Exception as e:
        print(f"[CE-WARNING] dense relevance check failed: {e}", file=sys.stderr)
        return results
    kept = []
    for r in results:
        score = cosine.get(str(r.get("id")))
        if score is not None and score >= threshold:
            kept.append({**r, "rrf_score": r.get("score"), "score": score})
    return kept


def search_with_fallback(
    dense_vector: Optional[List[float]] = None,
    sparse_vector: Optional[Tuple[List[int], List[float]]] = None,
    query_text: str = "",
    top_k: int = TOP_K_DEFAULT,
    score_threshold: float = SCORE_THRESHOLD_DEFAULT
) -> Tuple[List[Dict], str, float, float]:
    """
    4-level fallback cascade:
      1. Hybrid (dense + sparse + RRF) — normal mode
      2. Dense-only — if sparse fails or is None
      3. Lexical-only — if Qdrant goes down (ConnectionError, Timeout)
      4. SQLite keyword — if vault is inaccessible
    
    Returns (results, fallback_level, qdrant_latency_ms, fallback_latency_ms).
    """
    fallback_level = "hybrid"
    qdrant_latency_ms = 0.0
    t0 = time.perf_counter()

    # Level 1 or 2: never send a null query (Qdrant may return arbitrary points).
    try:
        if dense_vector is None:
            raise ValueError("Dense embedding unavailable")
        t_q0 = time.perf_counter()
        if sparse_vector is not None:
            resp = requests.post(
                f"{QDRANT_URL}/collections/{COLLECTION}/points/query",
                headers={"Content-Type": "application/json", **({"api-key": os.environ["QDRANT_API_KEY"]} if os.environ.get("QDRANT_API_KEY") else {})},
                json={
                    "prefetch": [
                        {"query": dense_vector, "using": "dense", "limit": top_k * 3, "filter": NOT_ARCHIVED},
                        {"query": {"indices": sparse_vector[0], "values": sparse_vector[1]},
                         "using": "sparse", "limit": top_k * 3, "filter": NOT_ARCHIVED},
                    ],
                    "query": {"fusion": "rrf"},
                    "limit": top_k * 2,
                    "with_payload": True,
                    "filter": NOT_ARCHIVED,
                },
                timeout=REQUEST_TIMEOUT + 5,
            )
            fallback_level = "hybrid"
        else:
            resp = requests.post(
                f"{QDRANT_URL}/collections/{COLLECTION}/points/query",
                headers={"Content-Type": "application/json", **({"api-key": os.environ["QDRANT_API_KEY"]} if os.environ.get("QDRANT_API_KEY") else {})},
                json={
                    "query": dense_vector,
                    "using": "dense",
                    "limit": top_k,
                    "with_payload": True,
                    "filter": NOT_ARCHIVED,
                },
                timeout=REQUEST_TIMEOUT,
            )
            fallback_level = "dense-only"

        _warn_dimension_mismatch(resp, COLLECTION)
        resp.raise_for_status()
        qdrant_latency_ms = (time.perf_counter() - t_q0) * 1000
        data = resp.json()
        # Hybrid ranks by RRF, whose scores say nothing about relevance; the
        # dense cosine gates hybrid results below, as it gates dense-only ones.
        # All the candidates the hybrid query returned (limit: top_k * 2) pass
        # the gate before the cut to top_k: truncating first drops a relevant
        # hit whose RRF rank sits behind an irrelevant one.
        results = _points_to_results(
            data,
            score_threshold=score_threshold,
            apply_threshold=(sparse_vector is None),
            top_k=top_k * 2 if sparse_vector is not None else top_k,
            fallback_level=fallback_level,
        )
        if sparse_vector is not None and results:
            results = _dense_gate(results, dense_vector, score_threshold)[:top_k]

        if not results and sparse_vector is not None and dense_vector is not None:
            t_q2 = time.perf_counter()
            resp = requests.post(
                f"{QDRANT_URL}/collections/{COLLECTION}/points/query",
                headers={"Content-Type": "application/json", **({"api-key": os.environ["QDRANT_API_KEY"]} if os.environ.get("QDRANT_API_KEY") else {})},
                json={
                    "query": dense_vector,
                    "using": "dense",
                    "limit": top_k,
                    "with_payload": True,
                    "filter": NOT_ARCHIVED,
                },
                timeout=REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            qdrant_latency_ms = (time.perf_counter() - t_q2) * 1000
            results = _points_to_results(
                resp.json(),
                score_threshold=score_threshold,
                apply_threshold=True,
                top_k=top_k,
                fallback_level="dense-only",
            )
            fallback_level = "dense-only"

        # Qdrant answered. No result above the threshold means nothing in the
        # wiki is relevant: the lexical levels are for when Qdrant fails, not
        # a way to find something for an unrelated question.
        fallback_latency_ms = (time.perf_counter() - t0) * 1000
        return results, fallback_level, qdrant_latency_ms, fallback_latency_ms
    except requests.exceptions.ConnectionError:
        print("[CE-FALLBACK] Qdrant unavailable (ConnectionError), falling back to lexical search.", file=sys.stderr)
    except requests.exceptions.Timeout:
        print("[CE-FALLBACK] Qdrant timeout, falling back to lexical search.", file=sys.stderr)
    except Exception as e:
        # Unexpected Qdrant error (e.g. SparseIndexError, 5xx, etc.)
        # If sparse_vector existed, it might be a sparse error — try dense-only
        if sparse_vector is not None and "sparse" in str(e).lower():
            print(f"[CE-FALLBACK] Sparse index failed ('{e}'), trying dense-only...", file=sys.stderr)
            try:
                t_q2 = time.perf_counter()
                resp = requests.post(
                    f"{QDRANT_URL}/collections/{COLLECTION}/points/query",
                    headers={"Content-Type": "application/json", **({"api-key": os.environ["QDRANT_API_KEY"]} if os.environ.get("QDRANT_API_KEY") else {})},
                    json={
                        "query": dense_vector,
                        "using": "dense",
                        "limit": top_k,
                        "with_payload": True,
                    "filter": NOT_ARCHIVED,
                    },
                    timeout=REQUEST_TIMEOUT,
                )
                resp.raise_for_status()
                qdrant_latency_ms = (time.perf_counter() - t_q2) * 1000
                data = resp.json()
                results = []
                raw_results = data.get("result", {})
                points = raw_results if isinstance(raw_results, list) else raw_results.get("points", [])
                for r in points:
                    score = r.get("score", 0)
                    if score < score_threshold:
                        continue
                    payload = r.get("payload", {})
                    results.append({
                        "id": r.get("id", "unknown"),
                        "score": score,
                        "title": payload.get("title", "Untitled"),
                        "content_preview": _strip_prompt_injection((payload.get("text", "") or "")[:400]),
                        "source": payload.get("source", "unknown"),
                        "tags": payload.get("tags", [])
                    })
                if results:
                    fallback_latency_ms = (time.perf_counter() - t0) * 1000
                    print("[CE-FALLBACK] Dense-only worked after sparse error.", file=sys.stderr)
                    return results, "dense-only", qdrant_latency_ms, fallback_latency_ms
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
                print("[CE-FALLBACK] Qdrant also unavailable for dense-only — lexical fallback.", file=sys.stderr)
            except Exception as e2:
                print(f"[CE-FALLBACK] Dense-only also failed: {e2}", file=sys.stderr)
        else:
            print(f"[CE-FALLBACK] Qdrant general error ({e}), falling back to lexical.", file=sys.stderr)

    # Level 3: Lexical search in vault
    terms = tokenize_query(query_text)
    lexical_results = lexical_search_in_vault(terms, top_k=top_k)
    if lexical_results:
        fallback_latency_ms = (time.perf_counter() - t0) * 1000
        return lexical_results, "lexical", qdrant_latency_ms, fallback_latency_ms

    # Level 4: SQLite keyword search
    sqlite_results = sqlite_keyword_search(terms, top_k=top_k)
    if sqlite_results:
        fallback_latency_ms = (time.perf_counter() - t0) * 1000
        return sqlite_results, "sqlite", qdrant_latency_ms, fallback_latency_ms

    # Nothing worked
    fallback_latency_ms = (time.perf_counter() - t0) * 1000
    print("[CE-FALLBACK] All fallback levels exhausted.", file=sys.stderr)
    return [], "none", qdrant_latency_ms, fallback_latency_ms


def update_last_accessed_at(chunk_ids: list) -> None:
    """
    Update last_accessed_at on chunks returned by search.
    Reset decay for chunks that are actually being used.
    Fail-open: never breaks the critical query path.
    """
    if not chunk_ids:
        return
    try:
        now = datetime.now().astimezone().isoformat()
        requests.post(
            f"{QDRANT_URL}/collections/{COLLECTION}/points/payload",
            headers={"Content-Type": "application/json", **({"api-key": os.environ["QDRANT_API_KEY"]} if os.environ.get("QDRANT_API_KEY") else {})},
            json={
                "points": chunk_ids,
                "payload": {"last_accessed_at": now},
            },
            timeout=5,
        )
    except Exception as e:
        print(f"[CE-WARNING] Failed to update last_accessed_at: {e}", file=sys.stderr)


def enhance_prompt(
    user_message: str,
    top_k: int = TOP_K_DEFAULT,
    score_threshold: float = SCORE_THRESHOLD_DEFAULT,
    format_mode: str = "markdown",
    hybrid: bool = True,
    session_id: Optional[str] = None,
    generation_model: str = "unknown",
) -> str:
    """
    Return a context block with relevant vault content (hybrid dense+BM25),
    or an empty string if nothing relevant found / services offline.
    Register lineage with chunk provenance and generated context hash.
    """
    # Resolve session_id
    if session_id is None:
        session_id = os.environ.get("HERMES_SESSION_ID", "standalone")

    # Skip very short or irrelevant queries
    if len(user_message.strip()) < 5:
        return ""

    # Very short or social query — skip
    social_keywords = {"hi", "hello", "hey", "yo", "sup", "ok", "thanks", "bye", "okay", "great"}
    if user_message.strip().lower() in social_keywords:
        return ""

    dense_vector = embed_query(user_message)
    sparse_vector = None
    if hybrid:
        sparse_vector = embed_query_sparse(user_message)

    # Fallback cascade: hybrid → dense-only → lexical → sqlite
    hits, fallback_level, qdrant_latency_ms, fallback_latency_ms = search_with_fallback(
        dense_vector=dense_vector,
        sparse_vector=sparse_vector,
        query_text=user_message,
        top_k=top_k,
        score_threshold=score_threshold
    )

    # If empty and we had no embedding, try pure lexical
    if not hits and dense_vector is None:
        terms = tokenize_query(user_message)
        lexical_results = lexical_search_in_vault(terms, top_k=top_k)
        if lexical_results:
            hits = lexical_results
            fallback_level = "lexical"

    if not hits:
        # Emit telemetry even when empty (records that search ran and returned nothing)
        emit_telemetry({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "session_id": session_id,
            "query": user_message,
            "retrieval_mode": fallback_level,
            "retrieved_chunk_ids": [],
            "semantic_scores": [],
            "rerank_scores": [],
            "final_context_tokens": 0,
            "fallback_level": {"hybrid": 0, "dense-only": 1, "lexical": 2, "sqlite": 3, "none": -1}.get(fallback_level, -1),
            "llm_response_quality": None,
            "qdrant_latency_ms": round(qdrant_latency_ms, 2),
            "fallback_latency_ms": round(fallback_latency_ms, 2),
        })
        return ""

    # Update last_accessed_at for returned chunks (reset decay on real usage)
    retrieved_chunk_ids = [h["id"] for h in hits]
    update_last_accessed_at(retrieved_chunk_ids)

    if format_mode == "markdown":
        lines = ["\n## Relevant Context from Vault\n"]
        for i, h in enumerate(hits, 1):
            lines.append(f"### [{i}] {h['title']} (score: {h['score']:.2f})")
            lines.append(f"- **Source:** `{h['source']}` | Tags: {', '.join(str(t) for t in h['tags'])}")
            lines.append(f"- **Excerpt:** {h['content_preview']}...")
            lines.append("")
        context_str = "\n".join(lines)
    elif format_mode == "compact":
        parts = []
        for h in hits:
            parts.append(f"[{h['title'][:40]}] (s:{h['score']:.2f})")
        context_str = "\n".join(parts)
    else:
        context_str = json.dumps(hits, indent=2, ensure_ascii=False)

    generation_context_hash = hashlib.sha256(context_str.encode("utf-8")).hexdigest()[:32]

    register_lineage(
        session_id=session_id,
        query=user_message,
        retrieved_chunk_ids=retrieved_chunk_ids,
        generation_context_hash=generation_context_hash,
        generation_model=generation_model,
    )

    # Extract scores for telemetry
    semantic_scores = [h.get("score", 0) for h in hits]
    # For rerank_scores, use the same scores (internal Qdrant RRF, not exposed via simple API)
    rerank_scores = semantic_scores[:]

    final_context_tokens = estimate_tokens(context_str)

    emit_telemetry({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "session_id": session_id,
        "query": user_message,
        "retrieval_mode": fallback_level,
        "retrieved_chunk_ids": retrieved_chunk_ids,
        "semantic_scores": semantic_scores,
        "rerank_scores": rerank_scores,
        "final_context_tokens": final_context_tokens,
        "fallback_level": {"hybrid": 0, "dense-only": 1, "lexical": 2, "sqlite": 3, "none": -1}.get(fallback_level, -1),
        "llm_response_quality": None,
        "qdrant_latency_ms": round(qdrant_latency_ms, 2),
        "fallback_latency_ms": round(fallback_latency_ms, 2),
    })

    return context_str


def main():
    parser = argparse.ArgumentParser(description="Context Enhancer — Hybrid search in knowledge_base")
    parser.add_argument("query", nargs="?", help="User message/query")
    parser.add_argument("--top-k", type=int, default=TOP_K_DEFAULT, help=f"Number of results (default: {TOP_K_DEFAULT})")
    parser.add_argument("--threshold", type=float, default=SCORE_THRESHOLD_DEFAULT, help=f"Minimum score (default: {SCORE_THRESHOLD_DEFAULT})")
    parser.add_argument("--format", choices=["markdown", "compact", "json"], default="markdown", help="Output format")
    parser.add_argument("--silent", action="store_true", help="Silent — return empty on error")
    parser.add_argument("--hybrid-off", action="store_true", help="Force dense-only (ignore BM25)")
    args = parser.parse_args()

    if not args.query:
        args.query = sys.stdin.read().strip() or "how ARQ worker works"

    try:
        result = enhance_prompt(
            args.query,
            top_k=args.top_k,
            score_threshold=args.threshold,
            format_mode=args.format,
            hybrid=not args.hybrid_off,
            generation_model=os.environ.get("HERMES_MODEL", "unknown"),
        )
        print(result)
    except Exception as e:
        if not args.silent:
            print(f"[CE-ERROR] {e}", file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    main()
