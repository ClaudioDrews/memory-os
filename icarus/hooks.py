"""Lifecycle hooks — memory capture, decision detection, creative tracking."""

import json
import importlib
import importlib.util
import logging
import os
import re
import sys
import unicodedata
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from . import state
from . import collapse as _collapse

# ── Memory OS host-scripts import path ──────────────────────────────────────
# ``_search_qdrant`` below uses ``from scripts.context_enhancer import ...``.
# That import needs the Memory OS repository root on sys.path. When Hermes
# loads this plugin the root is NOT added automatically, the import raises
# ModuleNotFoundError, and the failure is swallowed by the fail-open handler —
# so no [qdrant] block is ever injected. Set MEMORY_OS_ROOT to override; the
# default derivation works when hooks.py sits inside the repository
# (<root>/icarus/hooks.py) and is skipped otherwise.
import sys as _sys

_MEMORY_OS_ROOT = os.environ.get("MEMORY_OS_ROOT", "").strip()
if not _MEMORY_OS_ROOT:
    _candidate = Path(__file__).resolve().parent.parent
    if (_candidate / "scripts" / "context_enhancer.py").exists():
        _MEMORY_OS_ROOT = str(_candidate)
if _MEMORY_OS_ROOT and _MEMORY_OS_ROOT not in _sys.path:
    _sys.path.insert(0, _MEMORY_OS_ROOT)

logger = logging.getLogger(__name__)


def _env_num(name, default, cast):
    """Read a numeric env var without ever failing the import.

    An unset variable keeps its default in silence; an empty or invalid one
    keeps the default and says so in one warning. A float also accepts a comma
    as the decimal separator: the profile .env is written by the installer and
    edited by hand, and ICARUS_WIKI_SCORE_THRESHOLD=0,45 used to reach float()
    at import, raise, and take the whole plugin down with no warning to the
    user. Integers stay strict.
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
        logger.warning("icarus: invalid %s=%r — using default %r", name, raw, default)
        return default


# ── LLM extraction key ──
_OPENROUTER_KEY = (
    os.environ.get("OPENROUTER_FULL_API_KEY", "")
    or os.environ.get("OPENROUTER_DS_API_KEY", "")
    or os.environ.get("OPENROUTER_API_KEY", "")
)
_DEEPSEEK_KEY = os.environ.get("DEEPSEEK_API_KEY", "")

# Provider-agnostic endpoint resolution.
# Consumers call _resolve_llm_endpoint() and _resolve_llm_headers()
# instead of reading the globals or hardcoding URLs.
# Priority: 1) ICARUS_ENDPOINT + ICARUS_API_KEY_ENV override,
#           2) DEEPSEEK_API_KEY → api.deepseek.com,
#           3) OPENROUTER_API_KEY → openrouter.ai (existing behaviour).
_ICARUS_ENDPOINT = os.environ.get("ICARUS_ENDPOINT", "").strip().rstrip("/")
_ICARUS_API_KEY_ENV = os.environ.get("ICARUS_API_KEY_ENV", "").strip()

_EXTRACTION_MODEL = os.environ.get("ICARUS_EXTRACTION_MODEL", "deepseek/deepseek-v4-flash")
# Default matches the value setup/install.md marks "strongly recommended".  The
# documented default extraction model is a reasoning model, and reasoning tokens
# are charged against this budget: at 1024 the JSON reply is often cut off
# mid-array (`finish_reason=length`), the parse fails, and capture silently
# writes nothing.
_EXTRACTION_MAX_TOKENS = _env_num("ICARUS_EXTRACTION_MAX_TOKENS", 4096, int)
_MEMORY_DEGRADED_WARNING = os.environ.get(
    "ICARUS_MEMORY_DEGRADED_WARNING",
    "⚠️ Semantic Wiki search is temporarily unavailable; this response may use incomplete context.",
).strip()


def _resolve_llm_endpoint() -> str:
    """Return the base URL for LLM chat completions.

    Priority:
      1. ``ICARUS_ENDPOINT`` env var (fully custom).
      2. ``api.deepseek.com/v1/chat/completions`` when ``DEEPSEEK_API_KEY`` is set.
      3. ``https://openrouter.ai/api/v1/chat/completions`` (default / legacy).
    """
    if _ICARUS_ENDPOINT:
        return _ICARUS_ENDPOINT
    if _DEEPSEEK_KEY:
        return "https://api.deepseek.com/v1/chat/completions"
    return "https://openrouter.ai/api/v1/chat/completions"


def _resolve_llm_api_key() -> str:
    """Return the API key for the resolved endpoint.

    Priority (mirrors _resolve_llm_endpoint):
      1. The env var named by ``ICARUS_API_KEY_ENV``, if set.
      2. ``DEEPSEEK_API_KEY`` when available.
      3. ``OPENROUTER_API_KEY`` (default).
    """
    if _ICARUS_API_KEY_ENV:
        custom_key = os.environ.get(_ICARUS_API_KEY_ENV, "")
        if custom_key:
            return custom_key
    if _DEEPSEEK_KEY:
        return _DEEPSEEK_KEY
    return _OPENROUTER_KEY


def _resolve_llm_headers(api_key: str) -> dict:
    """Return the HTTP headers for the resolved endpoint."""
    endpoint = _resolve_llm_endpoint()
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    # OpenRouter requires referer + title headers
    if "openrouter.ai" in endpoint:
        headers["HTTP-Referer"] = "https://hermes-agent.local"
        headers["X-Title"] = "Icarus Session Extraction"
    return headers


def _resolve_llm_model() -> str:
    """Return the model name compatible with the resolved endpoint.

    ``ICARUS_ENDPOINT`` is provider-agnostic: the configured
    ``ICARUS_EXTRACTION_MODEL`` is sent verbatim, including ``provider/model``
    and ``org/model`` slugs used by OpenAI-compatible gateways.
    OpenRouter also keeps those slugs.
    Only the automatic direct DeepSeek fallback (``api.deepseek.com``) strips
    a leading ``provider/`` prefix, so a leftover default of
    ``deepseek/deepseek-v4-flash`` still reaches the DeepSeek API.
    """
    model = _EXTRACTION_MODEL
    if _ICARUS_ENDPOINT:
        return model
    endpoint = _resolve_llm_endpoint()
    host = (urllib.parse.urlsplit(endpoint).hostname or "").lower()
    if host == "api.deepseek.com" and "/" in model:
        # Direct DeepSeek expects a bare model name.
        _, bare = model.split("/", 1)
        return bare
    return model


class _SameHostRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow same-host redirects; refuse any hop to a different hostname.

    ``urllib`` copies request headers, including ``Authorization``, onto the
    redirected request. Blocking cross-host redirects keeps the extraction
    API key from being forwarded to another host.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        old_host = (urllib.parse.urlsplit(req.full_url).hostname or "").lower()
        new_host = (urllib.parse.urlsplit(target).hostname or "").lower()
        if old_host != new_host:
            logger.warning(
                "icarus: blocked cross-host redirect from %s to %s",
                old_host or "(unknown)", new_host or "(unknown)",
            )
            raise urllib.error.HTTPError(
                req.full_url, code,
                "icarus: blocked cross-host redirect",
                headers, fp,
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_LLM_OPENER = urllib.request.build_opener(_SameHostRedirectHandler)


def _open_llm_request(req, timeout=45):
    """Open an LLM extraction request without following cross-host redirects."""
    return _LLM_OPENER.open(req, timeout=timeout)


# ── Truncation limits (env-configurable) ──
_RESULT_MAX = _env_num("ICARUS_RESULT_MAX_CHARS", 500, int)
_TASK_MAX = _env_num("ICARUS_TASK_MAX_CHARS", 300, int)

# ── System injection detection ──
_SYSTEM_PREFIXES = (
    "[IMPORTANT:",
    "[SYSTEM:",
    "You are running as a scheduled",
)


def _is_system_injection(text):
    """Return True if text starts with a known orchestrator/system preamble."""
    stripped = text.strip()
    return any(stripped.startswith(p) for p in _SYSTEM_PREFIXES)

# use shared regexes from state for decision/outcome/completion detection
# keep local regexes only for creative tracking (broader set)
_THEME_RE = re.compile(
    r"(?i)\b(decided|resolved|completed|fixed|deployed|shipped|reviewed|approved|rejected|built|created)\b"
)
_EVAL_RE = re.compile(
    r"(?i)\b(worked well|didn't work|failed|succeeded|learned|noticed|realized|discovered|finding|insight|improvement)\b"
)
_QUESTION_RE = re.compile(
    r"(?i)\b(what if|wonder|curious about|want to try|experiment with|explore|investigate|test whether)\b"
)
_STOPWORDS = frozenset(
    "this that with from have been were will about would could should their there "
    "these them then when what which some other more also just like very into only "
    "than over such make made most each does done being".split()
)

# ── Topic overlap tracking ──
_last_query_tokens: set = set()

# ── Per-session injection dedup (reset on session start) ──
_injected_fabric: set = set()
_injected_qdrant: set = set()
_injected_sessions: set = set()


def _load_context_enhancer():
    """Load context_enhancer in both source and mounted Hermes layouts.

    Upstream source checkouts expose ``scripts`` as an importable namespace
    package. Container deployments commonly mount the single helper below the
    Hermes data directory while the agent process runs from another cwd, so
    that namespace is absent from ``sys.path``. Resolve that layout explicitly
    instead of making retrieval depend on the process working directory.
    """
    try:
        return importlib.import_module("scripts.context_enhancer")
    except ModuleNotFoundError as exc:
        if exc.name not in ("scripts", "scripts.context_enhancer"):
            raise

    candidates = []
    configured = os.environ.get("ICARUS_CONTEXT_ENHANCER_PATH", "").strip()
    if configured:
        candidates.append(Path(configured).expanduser())

    hermes_home = getattr(state, "HERMES_HOME", None)
    if hermes_home:
        candidates.append(Path(hermes_home) / "scripts" / "context_enhancer.py")

    candidates.append(Path(__file__).resolve().parents[1] / "scripts" / "context_enhancer.py")

    for candidate in candidates:
        if not candidate.is_file():
            continue
        module_name = "icarus_context_enhancer"
        cached = sys.modules.get(module_name)
        if cached is not None:
            return cached
        spec = importlib.util.spec_from_file_location(module_name, candidate)
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(module_name, None)
            raise
        return module

    raise ModuleNotFoundError(
        "context_enhancer.py was not found; set ICARUS_CONTEXT_ENHANCER_PATH"
    )


# Letters and digits in any script. "[a-z0-9]+" split "groenlândia" into
# "groenl" and "ndia" and "migração" into "migra" and "o": those fragments
# matched unrelated text, and an accented word in a question matched nothing
# in the fact index, whose FTS5 tokenizer stores "migracao".
_WORD_RE = re.compile(r"[^\W_]+")


def _fold(text):
    """Lowercase ``text`` and strip its accents, so "Groenlândia" is "groenlandia"."""
    normalized = unicodedata.normalize("NFKD", str(text or "").lower())
    return "".join(ch for ch in normalized if not unicodedata.combining(ch))


def _tokenize(text):
    """Content words of ``text``: whole words in any script, accent-folded."""
    words = set(_WORD_RE.findall(_fold(text)))
    return words - {"the", "a", "an", "is", "was", "are", "to", "of", "in", "for",
                    "on", "with", "it", "and", "or", "not", "i", "you", "can", "do",
                    "this", "that", "what", "how", "please", "help", "me", "my"}


def _ordered_tokens(text):
    """The content tokens of ``text`` in order of first appearance, each once.

    ``_tokenize`` returns a set, and the order in which a process iterates a
    set of strings depends on its hash seed. The FTS searches keep only the
    first eight tokens, so the same question built a different query in every
    process and could miss the session that held the answer. First appearance
    in the text is the same everywhere.
    """
    content = _tokenize(text)
    return [w for w in dict.fromkeys(_WORD_RE.findall(_fold(text))) if w in content]


def _extract_theme(text):
    words = re.findall(r"\b[a-z]{4,}\b", text.lower())
    filtered = [w for w in words[:30] if w not in _STOPWORDS][:3]
    return " ".join(filtered) if filtered else ""


def _sanitize_learning(s: str) -> str:
    """Remove unpaired backticks that would produce orphaned markdown."""
    if s.count('`') % 2 != 0:
        s = s.replace('`', '')
    if s.count('```') % 2 != 0:
        s = s.replace('```', '')
    return s.strip()


def _extract_sentence(text, pattern):
    for s in re.split(r"[.!?\n]+", text):
        s = s.strip()
        if len(s) > 15 and pattern.search(s):
            return s[:120]
    return ""


# ── Hooks ────────────────────────────────────────────────

def on_session_start(session_id="", platform="", **kwargs):
    """Load context: SOUL + pending handoffs + recent entries + creative state."""
    global _last_query_tokens
    _last_query_tokens = set()
    _injected_fabric.clear()
    _injected_qdrant.clear()
    _injected_sessions.clear()
    state.session_id = session_id
    state.exchanges = []
    state.pending_events = []
    state._recall_log = []

    creative = state.load_creative()
    creative["cycle"] += 1
    state.save_creative(creative)

    parts = []

    soul = state.load_soul()
    if soul:
        parts.append(soul.strip())

    # pending work (handoff-aware)
    open_tasks, reviews, open_tickets = state.read_pending()
    if open_tasks:
        parts.append(f"[fabric] {len(open_tasks)} item(s) assigned to you:")
        for t in open_tasks[:5]:
            src = t.get("agent", "?")
            entry_id = t.get("id", "?")
            etype = t.get("type", "task")
            parts.append(f"  - {src}: {t.get('summary', '?')} ({etype}, id {entry_id})")
        parts.append("  If reviewing, set review_of. If revising, set revises. Otherwise just complete the work.")

    if reviews:
        parts.append(f"[fabric] {len(reviews)} review(s) of your work:")
        for r in reviews[:5]:
            reviewer = r.get("agent", "?")
            entry_id = r.get("id", "?")
            ref = r.get("review_of", "")
            parts.append(f"  - {reviewer}: {r.get('summary', '?')} (review id {entry_id}, of {ref})")
        parts.append("  When you fix the issues, set revises to your original entry's agent:id.")

    if open_tickets:
        parts.append(f"[fabric] {len(open_tickets)} ticket(s) assigned to you:")
        for t in open_tickets[:5]:
            cid = t.get("customer_id", "?")
            src = t.get("agent", "?")
            entry_id = t.get("id", "?")
            parts.append(f"  - [{cid}] {t.get('summary', '?')} (from {src}, id {entry_id})")
        parts.append("  Carry customer_id forward when you resolve these.")

    # cross-agent feedback (non-pending items)
    if not open_tasks and not reviews:
        feedback = state.read_cross_agent(3)
        if feedback:
            parts.append("[fabric] from other agents:")
            for f in feedback:
                parts.append(f"  {f}")

    # recent entries
    entries = state.read_recent(limit=5)
    if entries:
        parts.append("[fabric] recent activity:")
        for e in entries:
            ts = e["timestamp"][:16] if e["timestamp"] else "?"
            parts.append(f"  [{ts}] {e['agent']}: {e['summary']}")

    # creative state
    if creative["questions"]:
        parts.append(f"[fabric] open questions: {'; '.join(creative['questions'][-3:])}")
    if creative["learnings"]:
        parts.append(f"[fabric] learnings: {'; '.join(creative['learnings'][-3:])}")

    context = "\n".join(parts)
    return {"context": context} if context else None


# Cosine a wiki chunk needs to be injected. The scale depends on the embedding
# model; setup.sh writes a measured value for the configured model, and 0.40
# is the one measured for the default paid model.
_WIKI_SCORE_THRESHOLD = _env_num("ICARUS_WIKI_SCORE_THRESHOLD", 0.40, float)


def _creative_context():
    """The agent's open questions and learnings, from Icarus' state file.

    Hermes loads MEMORY.md and USER.md into the system prompt but never
    CREATIVE.md, and it ignores what on_session_start returns, so this state
    reaches the model here, on the first turn of each session. Hermes also
    freezes MEMORY.md at session start, so the timing is the same.

    The state comes from state.load_creative() (.icarus-state.json in the
    Hermes home). CREATIVE.md is written from the same state at the end of
    each session (state.write_memory_file) and nothing reads it back.
    """
    try:
        creative = state.load_creative()
    except Exception:
        return ""
    lines = []
    questions = [q for q in creative.get("questions", []) if q][-5:]
    learnings = [ln for ln in creative.get("learnings", []) if ln][-5:]
    if questions:
        lines.append("  open questions:")
        lines += [f"  - {_sanitize_context_text(str(q), max_len=200)}" for q in questions]
    if learnings:
        lines.append("  learnings:")
        lines += [f"  - {_sanitize_context_text(str(ln), max_len=200)}" for ln in learnings]
    if not lines:
        return ""
    return "[creative] your creative state (CREATIVE.md):\n" + "\n".join(lines)


# ── Qdrant context injection ──────────────────────────────

_SOCIAL_CLOSERS = frozenset({
    "ok", "obrigado", "valeu", "beleza", "blz", "tks", "thanks",
    "👍", "👌", "✅", "feito", "certo", "confirmo", "entendido",
    "certo", "isso", "sim", "não", "claro", "perfeito", "ótimo"
})


def _is_social_close(text):
    """Return True if message is a social closer that shouldn't trigger search."""
    stripped = text.strip().lower()
    if stripped in _SOCIAL_CLOSERS:
        return True
    # Very short ASCII-only without technical markers
    if len(stripped) < 6 and stripped.isascii() and not any(
        c in stripped for c in "://.@#$_?"
    ):
        return True
    return False


def _search_qdrant_with_status(query, top_k=2, threshold=0.72):
    """Search Qdrant knowledge_base via context_enhancer pipeline.

    Returns ``(results, error_code)``. Failures remain fail-open, but callers
    receive a stable error code so degraded semantic recall is not silent.
    """
    results, error, _sessions = _semantic_recall(query, top_k=top_k, threshold=threshold)
    return results, error


def _semantic_recall(query, top_k=2, threshold=0.72, session_id=None, session_top_k=2):
    """Wiki search plus, when ``session_id`` is given, past conversations.

    One query embedding serves both: the knowledge base (hybrid, with the
    4-level fallback) and the conversation collection the worker fills from
    state.db (dense, gated by SESSION_SCORE_THRESHOLD, current session
    excluded, sessions deleted, hidden or archived since the last index run
    dropped). Returns ``(wiki_results, error_code, session_results)``.
    """
    session_hits = []
    old_api_key = os.environ.get("OPENROUTER_API_KEY")
    try:
        # context_enhancer reads OPENROUTER_API_KEY at module level;
        # set it temporarily, then restore in finally.
        if _OPENROUTER_KEY and not old_api_key:
            os.environ["OPENROUTER_API_KEY"] = _OPENROUTER_KEY

        context_enhancer = _load_context_enhancer()
        embedding = context_enhancer.embed_query_with_status(query)
        sparse = context_enhancer.embed_query_sparse(query)
        results, level, _qdrant_ms, _fallback_ms = context_enhancer.search_with_fallback(
            dense_vector=embedding.vector,
            sparse_vector=sparse,
            query_text=query,
            top_k=top_k,
            score_threshold=threshold,
        )
        error = embedding.error
        # "none" means every level failed: Qdrant (or the embedding) was
        # unavailable and the lexical and SQLite levels found nothing.
        if error is None and level in ("lexical", "sqlite", "none"):
            error = "qdrant_semantic_search_unavailable"
        if error is None and sparse is None and getattr(context_enhancer, "SPARSE_ERROR", None) == "fastembed_not_installed":
            # Hybrid search is a documented feature; without fastembed its
            # keyword half is gone on every turn, and nothing said so.
            logger.warning(
                "icarus: hybrid (BM25) retrieval is off - fastembed does not import from %s",
                getattr(context_enhancer, "_FASTEMBED_PYTHON", "the Hermes runtime"),
            )
            error = "hybrid_search_unavailable"
        if level in ("hybrid", "dense-only"):
            # Recall is use: reset the decay clock of the chunks returned, as
            # the CLI path (enhance_prompt) always did.
            ids = [r["id"] for r in results if r.get("id") not in (None, "unknown")]
            if ids:
                context_enhancer.update_last_accessed_at(ids)
        if session_id is not None and embedding.vector:
            try:
                session_hits = context_enhancer.search_sessions_semantic(
                    embedding.vector, exclude_session_id=session_id or "",
                    top_k=session_top_k,
                )
                # The index lags state.db by up to one run: drop what the
                # user has deleted, hidden or archived since.
                in_view = _visible_session_ids({h.get("session_id") for h in session_hits})
                if in_view is not None:
                    session_hits = [h for h in session_hits if h.get("session_id") in in_view]
            except Exception:
                logger.warning("icarus: semantic session search failed", exc_info=True)
        return results, error, session_hits
    except Exception:
        logger.warning("icarus: Qdrant semantic search failed", exc_info=True)
        return [], "semantic_search_failed", session_hits

    finally:
        # Restore original env state — never leave a mutation behind.
        if old_api_key is None:
            os.environ.pop("OPENROUTER_API_KEY", None)
        else:
            os.environ["OPENROUTER_API_KEY"] = old_api_key


def _search_qdrant(query, top_k=2, threshold=0.72):
    """Backward-compatible list-only Qdrant search helper."""
    results, _error = _search_qdrant_with_status(query, top_k, threshold)
    return results


def _memory_warning_context(error_code):
    """Build trusted prompt context that requires a visible user warning."""
    if error_code == "hybrid_search_unavailable":
        return (
            "[memory-retrieval-warning]\n"
            "Hybrid Wiki retrieval is degraded (hybrid_search_unavailable): BM25 keyword "
            "matching is off because fastembed is not installed for the Hermes runtime, "
            "so only dense semantic matches are retrieved and exact terms can be missed. "
            "Mention this limitation when it affects the answer."
        )
    warning = _MEMORY_DEGRADED_WARNING or (
        "⚠️ Semantic Wiki search is temporarily unavailable; "
        "this response may use incomplete context."
    )
    return (
        "[memory-retrieval-warning]\n"
        f"Dense semantic Wiki retrieval degraded ({error_code}). "
        "Mention this limitation when it affects the answer. Diagnostic summary:\n"
        f"{warning}"
    )


# ── Session history search (FTS5 over state.db) ──────────────


def _resolve_state_db():
    """Locate the Hermes session DB (profile-aware).

    Resolves via state.hermes_home() — which follows HERMES_HOME when a
    non-default profile is active — and falls back to the default profile's
    ~/.hermes/state.db.
    """
    import sqlite3  # noqa: F401 (ensure available)
    candidates = []
    home = getattr(state, "hermes_home", None)
    if callable(home):
        candidates.append(home() / "state.db")
    # Never cross into the default profile when an explicit profile has no DB.
    for c in candidates:
        if c and c.exists():
            return c
    return None


def _session_visibility_sql(cur):
    """WHERE conditions (on alias s) that keep the sessions still in view.

    A session deleted from state.db, hidden, or archived on purpose (user, CLI
    or API) is not recalled. The idle sweep's own archive (the auto_archived
    column) is housekeeping the next resume undoes, so those sessions stay.
    No condition when the columns are unknown.
    """
    import sqlite3
    try:
        cols = {row[1] for row in cur.execute("PRAGMA table_info(sessions)")}
    except sqlite3.Error:
        return []
    if "id" not in cols:
        return []
    out = ["s.id IS NOT NULL"]
    if "hidden" in cols:
        out.append("COALESCE(s.hidden, 0) = 0")
    if "archived" in cols:
        if "auto_archived" in cols:
            out.append("(COALESCE(s.archived, 0) = 0 OR COALESCE(s.auto_archived, 0) = 1)")
        else:
            out.append("COALESCE(s.archived, 0) = 0")
    return out


def _visible_session_ids(session_ids):
    """The ids among session_ids that are still in view in state.db.

    The conversation index is refreshed every few minutes, so a session
    deleted, hidden or archived in Hermes can still be in it for a while.
    Returns None when state.db cannot be read: the caller then keeps every hit.
    """
    import sqlite3
    ids = [s for s in session_ids if s]
    if not ids:
        return set()
    db = _resolve_state_db()
    if not db:
        return None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            cur = con.cursor()
            conditions = " AND ".join(_session_visibility_sql(cur))
            marks = ",".join("?" * len(ids))
            rows = cur.execute(
                f"SELECT s.id FROM sessions s WHERE s.id IN ({marks}) AND {conditions}", ids
            ).fetchall()
        finally:
            con.close()
    except Exception as e:
        logger.warning("icarus: session visibility check failed — %s", e)
        return None
    return {row[0] for row in rows}


def _merge_session_results(semantic, keyword, limit=3):
    """Semantic conversation hits first, then keyword (FTS5) hits from other
    sessions, at most ``limit`` and one per session."""
    out, seen = [], set()
    for hit in semantic or []:
        sid = hit.get("session_id", "")
        if sid in seen:
            continue
        seen.add(sid)
        out.append({
            "session_id": sid,
            "title": hit.get("title", ""),
            "when": hit.get("when", ""),
            "snippet": hit.get("text", ""),
            "score": hit.get("score"),
            "match": "semantic",
        })
    for hit in keyword or []:
        if hit.get("session_id", "") in seen:
            continue
        seen.add(hit.get("session_id", ""))
        out.append(hit)
    return out[:limit]


# ── [sessions] keyword layer: tokens, relevance gate, redaction ──────────────

# Function and generic words that are not evidence of relevance. The Fabric
# retriever's own lists are added to this one (see _session_word_lists): the
# layer keeps working without them, and "nome"/"informa" are not in them even
# though a question about a dog recalled two conversations that shared only
# those two words.
_SESSION_FALLBACK_WORDS = frozenset(
    _fold(word)
    for word in (
        # Portuguese function words
        "o os as um uma uns umas de do da dos das em no na nos nas por pelo pela "
        "pelos pelas para pra com sem sob sobre ao aos e ou mas que se é foi ser "
        "são era está estão estar ter tem têm há qual quais quem como onde quando "
        "porque eu você voce ele ela eles elas nós meu minha meus minhas seu sua "
        "seus suas isso isto esse essa este esta aquele aquela já não nao sim mais "
        "menos muito também só me te lhe nosso nossa "
        # Portuguese generic words
        "nome nomes informa informar informe informação informações dia dias hoje "
        "ontem amanhã semana ano anos hora tempo vez vezes pessoa pessoas cliente "
        "clientes coisa coisas caso forma jeito modo parte tipo exemplo dúvida "
        "pergunta resposta problema solução tarefa trabalho pode podem posso fazer "
        "faz feito usar usa ver dizer diz saber quer quero precisa preciso bom boa "
        "melhor novo nova grande pequeno importante atual "
        # English function and generic words
        "the a an is was are were be been being have has had do does did will "
        "would could should may might can to of in for on with at by from as into "
        "it its this that and or but not no if then than so up out about what which "
        "who how when where why i me my we our you your day days today week year "
        "time person people thing things way example question answer problem "
        "solution task work need want make made use used get know think see say "
        "tell ask give take keep find good bad best new old first last next right "
        "wrong"
    ).split()
)

# Words that say how to answer, not what is asked ("Responda em uma frase",
# "Please answer in one sentence"). The Fabric retriever's INSTRUCTION_WORDS
# are added to this one (see _session_word_lists), so the layer keeps working
# without it. Without them a question about Greenland recalled a conversation
# about a database migration because both ended with "Responda em uma frase".
_SESSION_FALLBACK_INSTRUCTION_WORDS = frozenset(
    _fold(word)
    for word in (
        "responda responder responde explique explicar resuma resumir liste listar "
        "informe informar diga escreva escrever detalhe detalhes breve curto curta "
        "longo longa frase frases texto palavras linhas paragrafo simples direto "
        "rapido favor obrigado obrigada ola oi "
        "please answer explain summarize summarise list describe write detail details "
        "brief short long sentence sentences words lines paragraph quick quickly simple "
        "thanks hello hi"
    ).split()
)

# Mirrors the Fabric gate: a query of up to three content words needs one of
# them in the message body, a longer one needs two.
_SESSION_MIN_MATCHES_SHORT = 1
_SESSION_MIN_MATCHES_LONG = 2

_session_words_cache = None


def _session_word_lists():
    """The words the [sessions] layer ignores, and its gate thresholds.

    Reuses the Fabric retriever's lists (STOP_WORDS, COMMON_WORDS,
    INSTRUCTION_WORDS) and its MIN_MATCHES_* thresholds so the two relevance
    gates cannot drift apart, and falls back to the built-in lists when the
    retriever cannot be loaded (an empty Fabric, a missing plugin file).
    Resolved once per process.
    """
    global _session_words_cache
    if _session_words_cache is not None:
        return _session_words_cache
    words = set(_SESSION_FALLBACK_WORDS) | set(_SESSION_FALLBACK_INSTRUCTION_WORDS)
    short, long_ = _SESSION_MIN_MATCHES_SHORT, _SESSION_MIN_MATCHES_LONG
    try:
        retriever = state._load_retriever()
    except Exception:
        retriever = None
    if retriever is not None:
        for attr in ("STOP_WORDS", "COMMON_WORDS", "INSTRUCTION_WORDS"):
            for word in getattr(retriever, attr, None) or ():
                words.add(_fold(word))
        try:
            short = int(getattr(retriever, "MIN_MATCHES_SHORT", short))
            long_ = int(getattr(retriever, "MIN_MATCHES_LONG", long_))
        except (TypeError, ValueError):
            short, long_ = _SESSION_MIN_MATCHES_SHORT, _SESSION_MIN_MATCHES_LONG
    _session_words_cache = (frozenset(words), short, long_)
    return _session_words_cache


def _session_tokens(text):
    """The [sessions] layer's content tokens of ``text``, in first-appearance order.

    Whole accented words, accent-folded, without function or generic words. The
    same list builds the FTS query and is the only evidence the gate accepts.
    First appearance is the same order in every process, so the query does not
    depend on a hash seed (D12).
    """
    words, _short, _long = _session_word_lists()
    ordered = dict.fromkeys(_WORD_RE.findall(_fold(text)))
    return [word for word in ordered if word not in words]


_REDACTION_MODULE = "icarus_redaction"
_redaction_warned = False


def _load_redaction():
    """``redact`` from docker/worker/tasks/redaction.py, loaded by path.

    Candidates, in order: ICARUS_REDACTION_PATH, the source checkout
    (<repo>/docker/worker/tasks/redaction.py) and <hermes_home>/scripts/redaction.py
    (the installer symlinks it there). The module is cached in sys.modules, so a
    later call costs nothing. Returns None when none of them provides ``redact``.
    """
    cached = sys.modules.get(_REDACTION_MODULE)
    if cached is not None:
        return getattr(cached, "redact", None)
    candidates = []
    configured = os.environ.get("ICARUS_REDACTION_PATH", "").strip()
    if configured:
        candidates.append(Path(configured).expanduser())
    candidates.append(
        Path(__file__).resolve().parents[1] / "docker" / "worker" / "tasks" / "redaction.py"
    )
    home = getattr(state, "hermes_home", None)
    try:
        hermes_home = home() if callable(home) else None
    except Exception:
        hermes_home = None
    if hermes_home:
        candidates.append(Path(hermes_home) / "scripts" / "redaction.py")
    for candidate in candidates:
        if not candidate.is_file():
            continue
        spec = importlib.util.spec_from_file_location(_REDACTION_MODULE, candidate)
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        sys.modules[_REDACTION_MODULE] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(_REDACTION_MODULE, None)
            continue
        redact = getattr(module, "redact", None)
        if callable(redact):
            return redact
        sys.modules.pop(_REDACTION_MODULE, None)
    return None


def _search_sessions(query, current_session_id="", top_k=2):
    """FTS5 search over prior session messages in state.db.

    Returns list of {session_id, title, when, snippet}, excluding the current
    session. Fail-open: returns [] on any error. Three rules of this layer: a
    candidate row is kept only when the query's own content words are in the
    message body (a title-only match is not evidence), ``when`` is UTC like the
    semantic layer's, and title and snippet are redacted before they leave.
    """
    global _redaction_warned
    import sqlite3
    redact = _load_redaction()
    if redact is None:
        # Fail closed for this layer only, and say so once per process: a pasted
        # key must never reach the prompt through [sessions].
        if not _redaction_warned:
            _redaction_warned = True
            logger.warning(
                "icarus: redaction module not found (ICARUS_REDACTION_PATH, "
                "docker/worker/tasks/redaction.py, <hermes_home>/scripts/redaction.py) "
                "— the [sessions] keyword layer returns nothing instead of injecting "
                "unredacted text",
            )
        return []
    db = _resolve_state_db()
    if not db:
        return []

    # FTS5 OR-query over the query's own content words (avoids AND over-filtering)
    toks = [t for t in _session_tokens(query) if len(t) >= 4][:8]
    if not toks:
        return []
    fts_query = " OR ".join(toks)
    _words, min_short, min_long = _session_word_lists()
    needed = min_short if len(toks) <= 3 else min_long
    wanted = set(toks)

    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        cur = con.cursor()
        in_view = "".join(f" AND {c}" for c in _session_visibility_sql(cur))
        # NOTE: snippet() cannot be combined with GROUP BY in the same SELECT
        # (FTS5 raises "unable to use function snippet in the requested
        # context"). Fetch top-ranked rows and dedup by session in Python.
        # The window is wider than top_k because the gate below rejects rows:
        # a relevant row must still be examined when single-word matches rank
        # above it.
        rows = cur.execute(
            f"""
            SELECT m.session_id AS session_id,
                   s.title       AS title,
                   s.started_at  AS started_at,
                   m.content     AS body,
                   snippet(messages_fts, 0, '', '', '…', 12) AS snip
            FROM messages_fts
            JOIN messages m ON m.id = messages_fts.rowid
            LEFT JOIN sessions s ON s.id = m.session_id
            WHERE messages_fts MATCH ?
              AND m.session_id != ?
              AND m.role IN ('user','assistant')
              {in_view}
            ORDER BY rank
            LIMIT 60
            """,
            (fts_query, current_session_id),
        ).fetchall()
        con.close()
    except Exception as e:
        logger.warning("icarus: session recall failed — %s", e, exc_info=True)
        return []

    out = []
    seen = set()
    for r in rows:
        # Evidence is in the message body: a row whose only match is the
        # session title recalls nothing. The count is over the query's own
        # content words, so nothing here depends on how many other sessions
        # or rows the database holds.
        body = set(_WORD_RE.findall(_fold(r["body"] or "")))
        if len(wanted & body) < needed:
            continue
        sid = r["session_id"]
        if sid in seen:
            continue
        seen.add(sid)
        # started_at is a Unix timestamp (float); render it in UTC, the format
        # the semantic layer derives from the ISO UTC payload timestamp.
        when = ""
        sa = r["started_at"]
        if sa:
            try:
                when = datetime.fromtimestamp(float(sa), tz=timezone.utc).strftime(
                    "%Y-%m-%d %H:%M")
            except (ValueError, TypeError, OSError):
                when = str(sa)[:16]
        out.append({
            "session_id": sid,
            "title": redact(str(r["title"] or "")),
            "when": when,
            "snippet": redact(str(r["snip"] or "").replace("\n", " ")),
        })
        if len(out) >= top_k:
            break
    return out


# ── fact_store search (FTS5 over memory_store.db) ────────────

# Facts rated unhelpful lose trust (fact_feedback); below the provider's own
# default min_trust_threshold they are not injected.
_FACT_MIN_TRUST = _env_num("ICARUS_FACT_MIN_TRUST", 0.3, float)


def _search_facts(query, top_k=3):
    """FTS5 search over durable facts in memory_store.db.

    Returns list of fact content strings. Fail-open: returns [] on error.
    Two rules, the ones the [sessions] layer follows: the FTS query is built
    from the query's own content words (function, generic and instruction
    words are not evidence), and a fact is injected only when enough of those
    words are in its content or tags. Without them a request to note a staging
    password recalled the PostgreSQL migration fact ("para", and "banco" in its
    tags) and a question about the team dog recalled the Farol fact ("chama").
    """
    import sqlite3
    db = Path.home() / ".hermes" / "memory_store.db"
    home = getattr(state, "hermes_home", None)
    if callable(home):
        db = home() / "memory_store.db"
    if not db.exists():
        return []

    words, min_short, min_long = _session_word_lists()
    toks = [t for t in _ordered_tokens(query) if len(t) >= 4 and t not in words][:8]
    if not toks:
        return []
    fts_query = " OR ".join(toks)
    needed = min_short if len(toks) <= 3 else min_long
    wanted = set(toks)

    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        cur = con.cursor()
        # The window is wider than top_k: the gate below rejects rows, and a
        # relevant fact must still be examined when weaker matches rank above.
        params = (fts_query, _FACT_MIN_TRUST, max(top_k * 8, 24))
        try:
            rows = cur.execute(
                """
                SELECT f.content AS content, f.tags AS tags, f.trust_score AS trust
                FROM facts_fts
                JOIN facts f ON f.fact_id = facts_fts.rowid
                WHERE facts_fts MATCH ?
                  AND COALESCE(f.trust_score, 0.5) >= ?
                ORDER BY rank
                LIMIT ?
                """,
                params,
            ).fetchall()
        except sqlite3.OperationalError:
            # A facts table without a tags column: the gate then looks at the
            # content alone instead of dropping the layer.
            rows = cur.execute(
                """
                SELECT f.content AS content, f.trust_score AS trust
                FROM facts_fts
                JOIN facts f ON f.fact_id = facts_fts.rowid
                WHERE facts_fts MATCH ?
                  AND COALESCE(f.trust_score, 0.5) >= ?
                ORDER BY rank
                LIMIT ?
                """,
                params,
            ).fetchall()
        con.close()
    except Exception as e:
        logger.warning("icarus: fact recall failed — %s", e, exc_info=True)
        return []

    out = []
    for r in rows:
        tags = r["tags"] if "tags" in r.keys() else ""
        body = set(_WORD_RE.findall(_fold(f"{r['content'] or ''} {tags or ''}")))
        if len(wanted & body) < needed:
            continue
        if r["content"]:
            out.append(r["content"][:200])
        if len(out) >= top_k:
            break
    return out


# ── Prompt injection sanitization ────────────────────────────

_INJECTION_PATTERNS = [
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
    # Triple-backtick code fences
    (re.compile(r"```"), "[code]"),
    # Markdown/javascript data: URLs in links and images
    (re.compile(r"(?i)(javascript|data)\s*:"), "sanitized:"),
    # XML/HTML injection: <script>, event handlers, iframes
    (re.compile(r"<\s*script[\s>]|on\w+\s*=|<\s*iframe[\s>]"), "[sanitized]"),
    # Known system prefixes
    (re.compile(r"(?i)\[IMPORTANT:.*?\]|\[SYSTEM:.*?\]|\[OVERRIDE:.*?\]"), "[REDACTED]"),
    # Control characters (keep newlines and tabs)
    (re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]"), ""),
    # Zero-width and invisible Unicode
    (re.compile(r"[\u200b-\u200f\u2028-\u202f\u2060-\u2064\ufeff]"), ""),
]


def _validate_safe_content(text: str) -> str:
    """Catch unknown attack patterns via heuristic:
    high density of directive/imperative language in a short span.
    Falls back to [SANITIZED] placeholder if heuristic triggers.
    """
    if not text or len(text) < 20:
        return text
    try:
        # Count directive-style phrases per character
        directivess = len(re.findall(
            r"(?i)\b(ignore|forget|disregard|override|replace|pretend|act\s+as|you\s+(are|must|will|shall))\b",
            text
        ))
        if directivess >= 3 and directivess / max(len(text), 1) > 0.02:
            return "[SANITIZED]"
        return text
    except Exception:
        return text


def _sanitize_context_text(text: str, max_len: int = 600) -> str:
    """Sanitize retrieved text before it enters the agent's context.
    Strips known injection patterns, validates safety, truncates.
    Fail-open: returns truncated original on error.
    """
    if not text:
        return ""
    try:
        result = str(text)
        for pattern, replacement in _INJECTION_PATTERNS:
            result = pattern.sub(replacement, result)
        # Safety heuristic catch
        result = _validate_safe_content(result)
        # Normalize excessive whitespace
        result = re.sub(r"\n{4,}", "\n\n\n", result)
        result = re.sub(r" {8,}", " ", result)
        return result.strip()[:max_len]
    except Exception:
        return str(text)[:max_len]


# ── Non-bijunctive recall collapse ───────────
# Master switch + tunables. Set ICARUS_COLLAPSE=0 to restore stock per-source
# emission (legacy behavior). All values fall back to collapse.DEFAULTS.
#
# Env parsing is hardened: a malformed value falls back to the default instead
# of raising at import time. Without this, a bad ICARUS_COLLAPSE_BUDGET would
# crash the entire hooks module on import — defeating the fail-open contract
# that only protects _apply_collapse. (tri-brain Codex BLOCKING, 2026-06-04)
# _env_num is defined near the top of the module, above its first use.


_COLLAPSE_ON = os.environ.get("ICARUS_COLLAPSE", "1").strip().lower() not in (
    "0", "false", "no", "off"
)
_COLLAPSE_BUDGET = _env_num("ICARUS_COLLAPSE_BUDGET", _collapse.DEFAULTS["budget"], int)
_COLLAPSE_PRUNE = _env_num("ICARUS_COLLAPSE_PRUNE_RATIO", _collapse.DEFAULTS["prune_ratio"], float)
# Tunables for the lexical/source balance. Raise overlap_weight toward 1.0 to
# favor query-token overlap; lower it to let each source's own ranking (recency,
# FTS, vector score, encoded via rank_decay) carry more weight — the lever for
# the "strong-but-low-overlap hit gets starved" tradeoff. (tri-brain Grok)
_COLLAPSE_DUP = _env_num("ICARUS_COLLAPSE_DUP_OVERLAP", _collapse.DEFAULTS["dup_overlap"], float)
_COLLAPSE_WEIGHT = _env_num("ICARUS_COLLAPSE_OVERLAP_WEIGHT", _collapse.DEFAULTS["overlap_weight"], float)
_COLLAPSE_DECAY = _env_num("ICARUS_COLLAPSE_RANK_DECAY", _collapse.DEFAULTS["rank_decay"], float)
# Hebbian cross-source amplify knobs (corroboration boosts salience).
_COLLAPSE_CORRO = _env_num("ICARUS_COLLAPSE_CORRO_OVERLAP", _collapse.DEFAULTS["corroboration_overlap"], float)
_COLLAPSE_GAIN = _env_num("ICARUS_COLLAPSE_AMPLIFY_GAIN", _collapse.DEFAULTS["amplify_gain"], float)
_COLLAPSE_CAP = _env_num("ICARUS_COLLAPSE_AMPLIFY_CAP", _collapse.DEFAULTS["amplify_cap"], float)
# Observability: ICARUS_COLLAPSE_DEBUG=1 logs the salience-ranked pool (what
# survived vs pruned, scores, cross-source corroboration) and a physical-entropy
# attestation hash over the survivor set — making a recall decision auditable
# and tamper-evident instead of a black box. (answers tri-brain Grok's
# "unobservable new surface" concern, 2026-06-04)
_COLLAPSE_DEBUG = os.environ.get("ICARUS_COLLAPSE_DEBUG", "0").strip().lower() in (
    "1", "true", "yes", "on"
)


def _fabric_text(e):
    summary = e.get("summary") or ""
    body = e.get("_body") or e.get("body") or ""
    return f"{summary} {body}".strip()


_EXCERPT_SENTENCES = 2
_EXCERPT_SENTENCE_CHARS = 200
_EXCERPT_CHARS = 400


def _fabric_context_excerpt(entry, query=""):
    """Render a bounded Fabric memory with both its label and useful evidence.

    The body excerpt is the two sentences that share the most tokens with the
    query, kept in the body's order. A single best sentence lost the value
    whenever an earlier sentence tied with it: a ``## Context`` line that
    restates the request matches the query as well as the line that holds the
    answer, and the first of the two used to win. Markdown headings are not
    candidates.
    """
    summary = _sanitize_context_text(entry.get("summary", ""), max_len=160)
    body = entry.get("_body") or entry.get("body") or ""
    body = _sanitize_context_text(body, max_len=6000)
    query_tokens = _tokenize(query)
    if body and query_tokens:
        sentences = [
            part.strip()
            for part in re.split(r"(?<=[.!?])\s+|\n+", body)
            if part.strip() and not part.strip().startswith("#")
        ]
        ranked = sorted(
            (
                (len(query_tokens & _tokenize(part)), index)
                for index, part in enumerate(sentences)
            ),
            key=lambda item: (-item[0], item[1]),
        )
        chosen = sorted(index for overlap, index in ranked[:_EXCERPT_SENTENCES] if overlap)
        if chosen:
            body = " ".join(sentences[i][:_EXCERPT_SENTENCE_CHARS] for i in chosen)
    body = body[:_EXCERPT_CHARS]
    if summary and body:
        return f"{summary}\n  {body}"
    return summary or body


def _qdrant_text(r):
    # Cover the common payload field names — a strong hit whose text lives in
    # `content`/`body`/`text` must not be mis-scored as weak because we only
    # looked at title+preview. Tokenize is set-based, so overlap between
    # content_preview and content is harmless. (tri-brain Codex SHOULD-FIX)
    fields = ("title", "content_preview", "content", "body", "text", "summary")
    return " ".join(str(r.get(f, "")) for f in fields if r.get(f)).strip()


def _session_text(s):
    return f"{s.get('title', '')} {s.get('snippet', '')}".strip()


def _log_collapse_debug(candidates, qtokens, survivors):
    """Log the salience-ranked pool + a physical-entropy attestation over the
    survivor set. Best-effort: never raises into the hot path."""
    try:
        kept_keys = {c.get("key") for c in survivors}
        # Use the SAME tunables the real collapse used, or the debug log would
        # report different salience/corroboration than the actual decision.
        ranked = _collapse.score_all(
            candidates, qtokens,
            overlap_weight=_COLLAPSE_WEIGHT, rank_decay=_COLLAPSE_DECAY,
            corroboration_overlap=_COLLAPSE_CORRO,
            amplify_gain=_COLLAPSE_GAIN, amplify_cap=_COLLAPSE_CAP,
        )
        ranked.sort(key=lambda r: r["salience"], reverse=True)
        logger.info("icarus collapse: %d candidates -> %d survivors",
                    len(candidates), len(survivors))
        for r in ranked:
            c = r["candidate"]
            mark = "KEEP" if c.get("key") in kept_keys else "prune"
            logger.info("  [%-5s] %-8s sal=%.3f corro=%d %s",
                        mark, str(c.get("source")), r["salience"],
                        r["corroboration"], str(c.get("text", ""))[:48])
        att = _collapse.attest(survivors)
        logger.info("  attestation: %s (nonce %s…, %d survivors, %s)",
                    att["hash"][:16], att["nonce"][:12], att["count"], att["algo"])
    except Exception:
        logger.debug("icarus: collapse debug logging failed", exc_info=True)


def _apply_collapse(query, fabric, qdrant, sessions, facts):
    """Run non-bijunctive collapse across all four source lists.

    Builds one unified candidate pool (each tagged with source + within-source
    rank), collapses it to a single salience-ranked budget, then filters each
    source list down to the survivors — preserving the exact dict shapes the
    emission code below already expects.

    Fail-open: on ANY error, returns the inputs unchanged so a collapse bug can
    never suppress memory injection. This is the whole safety contract.
    """
    try:
        qtokens = _collapse.tokenize(query)
        candidates = []

        for i, e in enumerate(fabric):
            candidates.append({
                "key": ("fabric", i), "source": "fabric",
                "text": _fabric_text(e), "score": None, "rank": i,
            })
        for i, r in enumerate(qdrant):
            sc = r.get("score")
            candidates.append({
                "key": ("qdrant", i), "source": "qdrant",
                "text": _qdrant_text(r),
                "score": float(sc) if isinstance(sc, (int, float)) else None,
                "rank": i,
            })
        for i, s in enumerate(sessions):
            sc = s.get("score") if s.get("match") == "semantic" else None
            candidates.append({
                "key": ("sessions", i), "source": "sessions",
                "text": _session_text(s),
                "score": float(sc) if isinstance(sc, (int, float)) else None,
                "rank": i,
            })
        for i, f in enumerate(facts):
            candidates.append({
                "key": ("facts", i), "source": "facts",
                "text": str(f), "score": None, "rank": i,
            })

        if not candidates:
            return fabric, qdrant, sessions, facts

        survivors = _collapse.collapse(
            candidates, qtokens,
            budget=_COLLAPSE_BUDGET, prune_ratio=_COLLAPSE_PRUNE,
            dup_overlap=_COLLAPSE_DUP, overlap_weight=_COLLAPSE_WEIGHT,
            rank_decay=_COLLAPSE_DECAY,
            corroboration_overlap=_COLLAPSE_CORRO,
            amplify_gain=_COLLAPSE_GAIN, amplify_cap=_COLLAPSE_CAP,
        )
        keep = {c["key"] for c in survivors}
        # A semantic conversation hit already passed a cosine gate; it matches
        # by meaning, so token overlap with the query is low by design and
        # must not prune it.
        keep |= {("sessions", i) for i, s in enumerate(sessions) if s.get("match") == "semantic"}

        if _COLLAPSE_DEBUG:
            _log_collapse_debug(candidates, qtokens, survivors)

        # Defensive: if collapse returned nothing despite real candidates, do
        # NOT suppress everything — fall back to unchanged inputs.
        if not keep:
            return fabric, qdrant, sessions, facts

        # Known limitation (tri-brain Grok SHOULD-FIX, accepted as tradeoff):
        # survivors are filtered again by the per-session _injected_* dedup sets
        # during emission below. A survivor that's already been injected this
        # session consumes a budget slot here and is then skipped at emission,
        # so the net injected count can be < budget. We accept this rather than
        # replicate the emission keying here (which would risk key drift); the
        # overlap-gate + per-session dedup already bound re-injection in practice.
        new_fabric = [e for i, e in enumerate(fabric) if ("fabric", i) in keep]
        new_qdrant = [r for i, r in enumerate(qdrant) if ("qdrant", i) in keep]
        new_sessions = [s for i, s in enumerate(sessions) if ("sessions", i) in keep]
        new_facts = [f for i, f in enumerate(facts) if ("facts", i) in keep]
        return new_fabric, new_qdrant, new_sessions, new_facts
    except Exception:
        # Fail-open: never let a collapse error block memory injection. Logged at
        # WARNING so a silently-disabled collapse is detectable in production
        # rather than only inferable from "did the right memories appear?".
        logger.warning("icarus: recall collapse failed — injecting unchanged",
                       exc_info=True)
        return fabric, qdrant, sessions, facts


def pre_llm_call(session_id="", user_message="", is_first_turn=False, **kwargs):
    """Inject relevant memories when topic changes (fabric + Qdrant)."""
    global _last_query_tokens
    if not user_message:
        return None

    tokens = _tokenize(user_message)
    if not tokens:
        # No content word to search with ("please help me", "👍"). The creative
        # block still belongs on the first turn, and no source can answer such
        # a message, so none of them is searched.
        if not is_first_turn:
            return None
        creative_block = _creative_context()
        return {"context": creative_block} if creative_block else None

    # Overlap gate: only suppress on NEAR-LITERAL repetition of the previous
    # turn (>0.85). The old 0.6 gate killed all injection in long single-topic
    # sessions — exactly when accumulated context matters most. We now keep
    # injecting and rely on per-source dedup (_injected_* sets) to avoid
    # repeating identical results turn after turn.
    if _last_query_tokens:
        overlap = len(tokens & _last_query_tokens) / max(len(tokens), 1)
        if overlap > 0.85:
            return None

    _last_query_tokens = tokens

    is_social = _is_social_close(user_message)
    creative_block = _creative_context() if is_first_turn else ""

    agent = state.AGENT_NAME or "agent"
    results = state.recall(user_message, max_results=5, agent=agent)

    # log fabric recall for telemetry (even if empty)
    if results:
        state.log_recall(user_message, results, source="pre_llm_call")

    # ── Qdrant search (independent of fabric) ──
    # Threshold lowered 0.72 → 0.55: legitimate queries scored 0.57-0.63 and
    # were silently filtered out by the old 0.72 gate.
    qdrant_results = []
    memory_warning = None
    if not is_social:
        qdrant_results, memory_warning, semantic_sessions = _semantic_recall(
            user_message, top_k=2, threshold=_WIKI_SCORE_THRESHOLD, session_id=session_id or "",
        )
    else:
        semantic_sessions = []

    # ── Session history (FTS5 over state.db) — the layer that holds
    #    "this was already built in a prior session". No automatic injection
    #    existed before; this is new. ──
    session_results = []
    if not is_social:
        session_results = _merge_session_results(
            semantic_sessions, _search_sessions(user_message, session_id, top_k=2)
        )

    # ── fact_store probe (durable user/environment facts) — first turn only,
    #    to avoid per-turn cost. ──
    fact_results = []
    if is_first_turn and not is_social:
        fact_results = _search_facts(user_message, top_k=3)

    logger.info(
        "ICARUS_RECALL: fabric=%d qdrant=%d sessions=%d facts=%d",
        len(results), len(qdrant_results),
        len(session_results), len(fact_results),
    )
    q_levels = sorted({str(r.get("fallback_level") or "") for r in qdrant_results if r.get("fallback_level")})
    if q_levels:
        logger.info("ICARUS_RECALL_QDRANT_LEVEL: %s", ",".join(q_levels))

    # ── Bail if nothing from any source ──
    if (not results and not qdrant_results and not session_results
            and not fact_results and not memory_warning and not creative_block):
        return None

    # ── Non-bijunctive collapse ──
    # Unify all four sources into one salience-ranked pool, prune weak paths
    # relative to the strongest, amplify the strong, and spend a single
    # cross-source budget. Replaces the stock "emit every per-source quota"
    # behavior. Fail-open: _apply_collapse returns inputs unchanged on error.
    if _COLLAPSE_ON:
        results, qdrant_results, session_results, fact_results = _apply_collapse(
            user_message, results, qdrant_results, session_results, fact_results
        )

    parts = []

    # A failed dense lookup must never be invisible. This trusted instruction
    # makes the assistant disclose the degraded Wiki/context recall before the
    # answer while the remaining Fabric/FTS/lexical layers stay fail-open.
    if memory_warning:
        parts.append(_memory_warning_context(memory_warning))

    if creative_block:
        parts.append(creative_block)

    # Fabric context (dedup against previously injected entry ids)
    if results:
        lines = ["[fabric] relevant to your request:"]
        emitted = 0
        for e in results:
            summary = _fabric_context_excerpt(e, user_message)
            eid = str(e.get("id", "")) or summary[:60]
            if eid in _injected_fabric:
                continue
            _injected_fabric.add(eid)
            ts = str(e.get("timestamp", ""))[:16] or "?"
            lines.append(f"  [{ts}] {e.get('agent', '?')}: {summary}")
            emitted += 1
        if emitted:
            parts.append("\n".join(lines))

    # Qdrant context (dedup against previously injected point ids)
    if qdrant_results:
        level = next((r.get("fallback_level") for r in qdrant_results if r.get("fallback_level")), "")
        qlabel = "[qdrant] knowledge base:"
        if level and level not in ("hybrid", "dense-only"):
            qlabel = f"[qdrant-{level}] knowledge base:"
        lines = [qlabel]
        emitted = 0
        for r in qdrant_results:
            rid = str(r.get("id", "")) or str(r.get("content_preview", ""))[:40]
            if rid in _injected_qdrant:
                continue
            _injected_qdrant.add(rid)
            source = r.get("source", "?")
            title = r.get("title", "")
            score = r.get("score", 0)
            label = f"{source}"
            if title:
                label = f"{source}: {title[:60]}"
            content = _sanitize_context_text(r.get("content_preview", ""))
            lines.append(f"  ### {label} (score: {score:.2f})\n  {content}")
            emitted += 1
        if emitted:
            parts.append("\n".join(lines))

    # Session history context (dedup against previously injected session ids)
    if session_results:
        lines = ["[sessions] prior conversations on this topic:"]
        emitted = 0
        for s in session_results:
            sid = s.get("session_id", "")
            if sid in _injected_sessions:
                continue
            _injected_sessions.add(sid)
            title = s.get("title") or "(untitled)"
            semantic = s.get("match") == "semantic"
            snippet = _sanitize_context_text(s.get("snippet", ""), max_len=400 if semantic else 200)
            when = s.get("when", "")
            tag = f" (semantic {float(s.get('score') or 0):.2f})" if semantic else ""
            lines.append(f"  [{when}] {title}{tag}: {snippet}")
            emitted += 1
        if emitted:
            parts.append("\n".join(lines))

    # fact_store context (first turn only)
    if fact_results:
        lines = ["[facts] durable facts about the user/environment:"]
        for f in fact_results:
            lines.append(f"  - {_sanitize_context_text(f, max_len=200)}")
        parts.append("\n".join(lines))

    if not parts:
        return None

    return {"context": "\n\n".join(parts)}


def post_llm_call(session_id="", user_message="", assistant_response="", platform="", **kwargs):
    """Capture high-value decisions + creative tracking."""
    if not assistant_response:
        return

    state.exchanges.append({
        "user": (user_message or "")[:200],
        "assistant": assistant_response[:500],
    })

    plat = platform or "cli"

    # Detector only: never write to disk here. Persistence is on_session_end.
    user_text = (user_message or "").strip()
    if (state.DECISION_RE.search(assistant_response)
            and state.OUTCOME_RE.search(assistant_response)
            and len(assistant_response) > 200
            and len(user_text) > 50):
        body = f"Task: {user_text[:_TASK_MAX]}\n\nResult: {assistant_response[:_RESULT_MAX]}"
        summary = assistant_response[:80].replace("\n", " ")
        entry_status = "completed" if state.COMPLETION_RE.search(assistant_response) else ""
        state.pending_events.append({
            "type": "decision",
            "content": body,
            "summary": summary,
            "platform": plat,
            "status": entry_status,
            "training_value": "high",
        })

    # creative tracking (uses broader _THEME_RE, doesn't write entries)
    _track_creative(assistant_response)


def _track_creative(assistant_response: str) -> None:
    """Fold one assistant answer into the creative state (themes, learnings, questions).

    Split out of post_llm_call so the session-isolated lifecycle can run the same
    tracking without post_llm_call's global side effects (state.exchanges,
    state.pending_events), which only hooks.on_session_end consumes.
    """
    creative = state.load_creative()
    changed = False

    if _THEME_RE.search(assistant_response):
        theme = _extract_theme(assistant_response)
        if theme and theme not in creative["themes"]:
            creative["themes"].append(theme)
            creative["themes"] = creative["themes"][-20:]
            changed = True

    if _EVAL_RE.search(assistant_response):
        learning = _extract_sentence(assistant_response, _EVAL_RE)
        if learning:
            learning = _sanitize_learning(learning)
        if learning and learning not in creative["learnings"]:
            creative["learnings"].append(learning)
            creative["learnings"] = creative["learnings"][-15:]
            changed = True

    if _QUESTION_RE.search(assistant_response):
        question = _extract_sentence(assistant_response, _QUESTION_RE)
        if question and question not in creative["questions"]:
            creative["questions"].append(question)
            creative["questions"] = creative["questions"][-15:]
            changed = True

    if changed:
        state.save_creative(creative)


# ── LLM-powered session extraction ────────────────────────

def _parse_json_robust(raw):
    """Extract JSON array/object from LLM output with markdown tolerances.

    Handles: ```json fences, leading text, trailing commas, whitespace.
    Returns parsed value on success, None on failure.
    """
    if not raw or not raw.strip():
        return None

    text = raw.strip()

    # Strip markdown code fences
    for fence in ("```json", "```"):
        if text.startswith(fence):
            text = text[len(fence):].lstrip()
        if text.endswith("```"):
            text = text[:-3].rstrip()

    # Find first JSON structure character
    for start_char in ("[", "{"):
        idx = text.find(start_char)
        if idx != -1:
            text = text[idx:]
            break

    # Attempt parse; progressively strip trailing characters on failure
    attempts = 0
    while attempts < 20:
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            # Strip last char and try again (handles trailing commas, extra })
            if text:
                text = text[:-1]
            attempts += 1
            continue

    return None


def _build_transcript(exchanges):
    """Build a compact transcript from session exchanges for LLM analysis."""
    lines = []
    for i, ex in enumerate(exchanges):
        user = (ex.get("user") or "").strip()
        assistant = (ex.get("assistant") or "").strip()
        if user:
            lines.append(f"[Turn {i+1} — User]\n{user[:500]}")
        if assistant:
            lines.append(f"[Turn {i+1} — Agent]\n{assistant[:800]}")
    return "\n\n".join(lines)


def _llm_extract_entries(transcript):
    """Use LLM to extract significant entries from session transcript.

    Returns list of dicts: {type, summary, content, training_value}
    Returns empty list on failure or if nothing worth preserving.
    """
    api_key = _resolve_llm_api_key()
    if not api_key:
        logger.warning("icarus: no LLM API key found (checked ICARUS_API_KEY_ENV, "
                        "DEEPSEEK_API_KEY, OPENROUTER_API_KEY) — skipping LLM extraction")
        return []

    prompt = (
        "You are a session archivist for an AI agent. Analyze this agent session "
        "transcript and extract ONLY significant entries worth preserving in a "
        "cross-agent knowledge base. Skip trivial sessions, greetings, and routine chatter.\n\n"
        "Do not extract statements that only repeat context already supplied to the agent "
        "during the session.\n\n"
        "For each significant entry, provide:\n"
        "- type: \"decision\" (technical decision with rationale), "
        "\"resolution\" (bug fix or problem solved), "
        "or \"note\" (discovery or learning)\n"
        "- summary: one line, max 80 chars, in the original language of the session\n"
        "- content: structured markdown with ## Context, ## Action/Decision, and ## Outcome. "
        "Include concrete details: commands, paths, error messages, decisions made.\n"
        "- training_value: \"high\" (outcome verified, artifact produced, decision with evidence), "
        "\"normal\" (useful context or progress), "
        "or \"low\" (marginal, but not zero)\n\n"
        "If the session contains NOTHING worth preserving across sessions, "
        "return an empty array: []\n\n"
        "Return ONLY valid JSON array, no other text:\n"
        '[{"type": "decision", "summary": "...", "content": "...", "training_value": "high"}, ...]'
    )

    payload = json.dumps({
        "model": _resolve_llm_model(),
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": transcript[:8000]}
        ],
        "max_tokens": _EXTRACTION_MAX_TOKENS,
        "temperature": 0.2
    }).encode("utf-8")

    try:
        endpoint = _resolve_llm_endpoint()
        req = urllib.request.Request(
            endpoint,
            data=payload,
            headers=_resolve_llm_headers(api_key)
        )
        resp = _open_llm_request(req, timeout=45)
        body = json.loads(resp.read().decode("utf-8"))
        choice = body["choices"][0]
        raw = choice["message"]["content"]

        # A reply cut off by the token budget cannot be parsed, and the caller
        # only sees "no entries". Say why, and how to fix it.
        if (choice.get("finish_reason") or "") == "length":
            logger.warning(
                "icarus: extraction reply truncated (finish_reason=length, "
                "max_tokens=%s) — nothing will be captured for this turn; raise "
                "ICARUS_EXTRACTION_MAX_TOKENS for this model (reasoning tokens "
                "count against it)", _EXTRACTION_MAX_TOKENS)

        # Parse JSON from response (robust — handles markdown fences, null)
        if raw is None:
            raise ValueError("DeepSeek returned content:null (response_format bug)")
        extracted = _parse_json_robust(raw)
        if isinstance(extracted, dict):
            # Some models return {entries: [...]} — unwrap
            for key in ("entries", "results", "items"):
                if key in extracted and isinstance(extracted[key], list):
                    extracted = extracted[key]
                    break
            else:
                # Single entry wrapped in dict
                if "type" in extracted:
                    extracted = [extracted]
                else:
                    extracted = []

        if not isinstance(extracted, list):
            logger.warning("icarus: LLM extraction returned non-list: %s", type(extracted))
            return []

        # Validate and filter
        valid = []
        allowed_types = {"decision", "resolution", "note"}
        for entry in extracted:
            if not isinstance(entry, dict):
                continue
            etype = entry.get("type", "")
            summary = entry.get("summary", "")
            content = entry.get("content", "")
            if etype not in allowed_types:
                continue
            if len(summary) < 10 or len(content) < 60:
                continue
            valid.append({
                "type": etype,
                "summary": summary[:80],
                "content": content[:2000],
                "training_value": entry.get("training_value", "normal")
            })

        # A model that answers with a different JSON shape (e.g. key/value pairs
        # instead of type/summary/content) is filtered out here; without this
        # line the caller only sees an empty list and the capture looks "empty".
        if extracted and not valid:
            logger.warning(
                "icarus: extraction returned %d entry/entries, all rejected by "
                "validation (need type in %s, summary >= 10 chars, content >= 60 "
                "chars) — nothing captured", len(extracted), sorted(allowed_types))

        return valid

    except (urllib.error.URLError, json.JSONDecodeError, KeyError, IndexError, ValueError,
            ConnectionError, TimeoutError, OSError) as e:
        logger.warning("icarus: LLM extraction failed (%s) — falling back to legacy", type(e).__name__)
        return []


def _legacy_session_write(platform, scores):
    """Fallback: original truncated session write (pre-LLM behavior)."""
    plat = platform or "cli"
    parts = []

    first_user = next(
        (
            ex["user"] for ex in state.exchanges
            if len(ex.get("user", "").strip()) > 50
            and not _is_system_injection(ex.get("user", ""))
        ),
        None
    )
    if first_user:
        parts.append(f"## Task\n{first_user[:_TASK_MAX]}")

    for ex in state.exchanges:
        resp = ex.get("assistant", "")
        if state.DECISION_RE.search(resp) and len(resp) > 100:
            parts.append(f"## Decision\n{resp[:500]}")
            break

    substantive = [ex for ex in state.exchanges if len(ex.get("assistant", "").strip()) > 100]
    if substantive:
        parts.append(f"## Result\n{substantive[-1]['assistant'][:_RESULT_MAX]}")

    content = "\n\n".join(parts) if parts else state.exchanges[-1].get("assistant", "")[:500]

    if substantive:
        result_text = substantive[-1]['assistant']
    else:
        result_text = content
    summary = re.sub(r"\s+", " ", result_text.replace("\n", " ")).strip()[:80]
    summary = re.sub(r"-{2,}", "—", summary)  # sanitize: prevent YAML frontmatter breakage

    if scores["total"] >= 0.6:
        tv = "high"
    elif scores["total"] >= 0.3:
        tv = "normal"
    else:
        tv = "low"

    state.write_entry("session", content, summary, platform=plat,
                     training_value=tv, status="completed")


def _summary_tokens(text):
    return {t for t in re.findall(r"[a-z0-9]{4,}", (text or "").lower())}


def _consolidate_candidates(pending, llm_entries, platform):
    """Single writer: LLM extracts win; regex candidates fill gaps only."""
    out = []
    seen = []
    for entry in llm_entries or []:
        item = {
            "type": entry.get("type") or "note",
            "content": entry.get("content") or "",
            "summary": entry.get("summary") or "",
            "platform": platform,
            "training_value": entry.get("training_value", "normal"),
            "status": "completed",
        }
        out.append(item)
        seen.append((_summary_tokens(item["summary"]), item["type"]))
    for cand in pending or []:
        tokens = _summary_tokens(cand.get("summary"))
        ctype = cand.get("type") or "decision"
        duplicate = False
        for stok, stype in seen:
            if stype != ctype or not tokens or not stok:
                continue
            overlap = len(tokens & stok) / max(len(tokens | stok), 1)
            if overlap >= 0.5:
                duplicate = True
                break
        if duplicate:
            continue
        out.append({
            "type": ctype,
            "content": cand.get("content") or "",
            "summary": cand.get("summary") or "",
            "platform": cand.get("platform") or platform,
            "training_value": cand.get("training_value", "high"),
            "status": cand.get("status") or "completed",
        })
        seen.append((tokens, ctype))
    return out


def on_session_end(session_id="", platform="", completed=False, **kwargs):
    """Score session, consolidate detectors, persist once."""
    creative = state.load_creative()
    state.write_memory_file(creative)

    if not state.exchanges:
        state.pending_events = []
        return

    scores = state.score_session()
    if scores["total"] < 0.2:
        state.pending_events = []
        return

    plat = platform or "cli"
    transcript = _build_transcript(state.exchanges)
    llm_entries = _llm_extract_entries(transcript)
    to_write = _consolidate_candidates(state.pending_events, llm_entries, plat)
    state.pending_events = []

    if to_write:
        for entry in to_write:
            state.write_entry(
                entry["type"],
                entry["content"],
                entry["summary"],
                platform=entry.get("platform") or plat,
                training_value=entry.get("training_value", "normal"),
                status=entry.get("status") or "completed",
            )
        logger.info("icarus: persisted %d fabric entries (llm=%d pending-merged)",
                    len(to_write), len(llm_entries or []))
    else:
        logger.info("icarus: LLM extraction produced nothing — using legacy truncation")
        _legacy_session_write(platform, scores)
