"""
Tasks — semantic index of the agent's conversations.

Hermes logs every message in state.db (SQLite). Its own session_search and the
Icarus [sessions] layer search that table by keyword (FTS5), so a question
asked in other words than the original conversation found nothing. This job
reads state.db read-only, groups each user message with the assistant replies
that follow it (one "exchange"), redacts common secret formats and upserts the
exchange into a dedicated Qdrant collection with dense and BM25 vectors. Icarus
searches that collection at recall time.

- Point ids are derived from (session id, user message id), so re-indexing an
  exchange replaces it instead of duplicating it.
- An exchange is indexed once it is closed: a later user message follows a
  reply in its session, or its last message is older than
  SESSION_INDEX_SETTLE_SECONDS. Questions sent before any reply share one
  exchange.
- A closed exchange with no reply yet holds the checkpoint until the reply
  arrives or SESSION_INDEX_ORPHAN_TTL_SECONDS passes, so a late answer is
  indexed with its question instead of being dropped.
- Progress lives in a small JSON state file next to state.db: the id below
  which every exchange is indexed, plus the content hash of each exchange
  indexed above it, so an unchanged exchange is never embedded twice.
- The most recently indexed exchanges are read again each run, so a reply
  edited after its exchange was indexed replaces the stale point.
- Tool messages, tool-call-only assistant turns and inactive (compacted or
  deleted) rows are skipped.
- Points of a conversation that left state.db (deleted, rewound, hidden or
  archived on purpose) are deleted from the collection on the next run.
"""
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from qdrant_client import AsyncQdrantClient
from qdrant_client.models import PointStruct

from services.embedding import get_embedding
from services.local_qdrant import ensure_collection
from services.sparse_embedding import get_sparse_embedding

logger = logging.getLogger("cognitive-worker.session-index")

COLLECTION_NAME = os.environ.get("COLLECTION_NAME", "knowledge_base")
SESSION_COLLECTION = os.environ.get("SESSION_COLLECTION") or f"{COLLECTION_NAME}_sessions"
STATE_DB_PATH = os.environ.get("STATE_DB_PATH", "/hermes/state.db")
SESSION_INDEX_STATE = os.environ.get(
    "SESSION_INDEX_STATE",
    str(Path(STATE_DB_PATH).with_name("memory-os-session-index.json")),
)
SESSION_INDEX_ENABLED = os.environ.get("SESSION_INDEX_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
SETTLE_SECONDS = int(os.environ.get("SESSION_INDEX_SETTLE_SECONDS", "600"))
MAX_EXCHANGES_PER_RUN = int(os.environ.get("SESSION_INDEX_MAX_PER_RUN", "200"))
# An exchange that settles without a reply is not indexed, but the reply may
# still arrive (a turn that outlasts the settle window). The checkpoint waits
# this long for it before giving the exchange up.
ORPHAN_TTL_SECONDS = int(os.environ.get("SESSION_INDEX_ORPHAN_TTL_SECONDS", "604800"))
# How many of the most recently indexed exchanges are read again each run, to
# notice an edit made after they were indexed.
RECHECK_MAX = int(os.environ.get("SESSION_INDEX_RECHECK_MAX", "500"))
READ_BATCH = 2000
PRUNE_PAGE = 500
_PRUNE_CHUNK = 400  # ids per IN (...) clause, under SQLite's variable limit
USER_CHARS = 1500
ASSISTANT_CHARS = 2500

_NAMESPACE = uuid.UUID("6f6a1f7e-3c55-4a0e-9d55-6d656d6f7279")

# Common secret formats. Conversations are indexed verbatim otherwise, and a
# pasted key must not become searchable context for every later prompt.
#
# A variable or URL parameter whose name says it holds a secret. Names match as
# whole words (my_api_key, API-KEY, senha, X-Amz-Signature), so "monkey" and
# "keystone" do not qualify.
_SECRET_NAME = (
    r"(?:[A-Za-z0-9]+[_\-])*"
    r"(?:api[_\-]?key|token|secret|password|passwd|pwd|senha|chave|key|signature)[0-9]*"
    r"(?:[_\-][A-Za-z0-9]+)*"
)
# A PEM body line: base64, an encryption header, or blank. Anything else (prose)
# ends the block, so a BEGIN without its END cannot swallow the rest of the
# conversation the way a ".*?" with re.S did.
_PEM_LINE = r"(?:[A-Za-z0-9+/=]{4,}|Proc-Type:[^\r\n]*|DEK-Info:[^\r\n]*|)"
_PEM = (
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"(?:(?:\r?\n" + _PEM_LINE + r"){0,200}?\r?\n-----END [A-Z ]*PRIVATE KEY-----"
    r"|(?:\r?\n" + _PEM_LINE + r"){0,200})"
)
# A standalone 40-character AWS secret access key: exactly 40 base64 characters
# with all three classes (a 40-character git SHA is lowercase hex and stays).
_AWS_SECRET = (
    r"(?<![A-Za-z0-9/+=])(?=[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=]))"
    r"(?=[A-Za-z0-9/+=]*[A-Z])(?=[A-Za-z0-9/+=]*[a-z])(?=[A-Za-z0-9/+=]*[0-9])"
    r"[A-Za-z0-9/+=]{40}"
)

# (pattern, replacement); \1 keeps the variable or parameter name.
_SECRET_PATTERNS = [
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), "[REDACTED]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|github_pat)_[A-Za-z0-9_]{20,}"), "[REDACTED]"),
    (re.compile(r"\bglpat-[A-Za-z0-9_\-]{16,}"), "[REDACTED]"),
    (re.compile(r"\bnpm_[A-Za-z0-9]{20,}"), "[REDACTED]"),
    (re.compile(r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}"), "[REDACTED]"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"), "[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"), "[REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_=\-]{8,}\.[A-Za-z0-9_=\-]{8,}\.[A-Za-z0-9_=\-]{8,}"), "[REDACTED]"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-+/=]{16,}"), "[REDACTED]"),
    (re.compile(_PEM), "[REDACTED]"),
    (re.compile(r"(?i)\b(" + _SECRET_NAME + r")\s*[=:]\s*(?:(['\"])(?:(?!\2).)+\2|[^\s'\"]{4,})"), r"\1=[REDACTED]"),
    (re.compile(_AWS_SECRET), "[REDACTED]"),
]


def redact(text: str) -> str:
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _clip(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def point_id(session_id: str, user_message_id: int) -> str:
    return str(uuid.uuid5(_NAMESPACE, f"{session_id}:{user_message_id}"))


def _load_state(path: str) -> dict:
    try:
        data = json.loads(Path(path).read_text())
        return {
            "checkpoint": int(data.get("checkpoint", 0)),
            "open": dict(data.get("open", {})),
            "recent": dict(data.get("recent", {})),
        }
    except (OSError, ValueError, TypeError):
        return {"checkpoint": 0, "open": {}, "recent": {}}


def _save_state(path: str, state: dict) -> None:
    target = Path(path)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, target)


def _columns(con: sqlite3.Connection, table: str) -> set:
    return {row[1] for row in con.execute(f"PRAGMA table_info({table})")}


def _session_join(session_cols: set) -> tuple[str, list[str]]:
    """JOIN clause and WHERE conditions that keep the sessions still in view.

    A session deleted from state.db, hidden, or archived on purpose (user, CLI
    or API) must not be indexed. The idle sweep's own archive (the
    auto_archived column) is housekeeping the next resume undoes, so those
    sessions stay. A schema without the sessions table, or without these
    columns, is read as before.
    """
    if "id" not in session_cols:
        return "", []
    conditions = []
    if "hidden" in session_cols:
        conditions.append("COALESCE(s.hidden, 0) = 0")
    if "archived" in session_cols:
        if "auto_archived" in session_cols:
            conditions.append("(COALESCE(s.archived, 0) = 0 OR COALESCE(s.auto_archived, 0) = 1)")
        else:
            conditions.append("COALESCE(s.archived, 0) = 0")
    return "JOIN sessions s ON s.id = m.session_id", conditions


def read_messages(db_path: str, after_id: int, limit: int = READ_BATCH) -> list[dict]:
    """User and assistant rows with text, after `after_id`, oldest first.

    Only rows of a session still in view are returned (see _session_join).
    """
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        cols = _columns(con, "messages")
        if not {"id", "session_id", "role", "content", "timestamp"} <= cols:
            logger.warning("Session index: unexpected messages schema, skipping")
            return []
        where = ["m.id > ?", "m.role IN ('user', 'assistant')"]
        if "active" in cols:
            where.append("COALESCE(m.active, 1) = 1")
        session_cols = _columns(con, "sessions")
        join, visible = _session_join(session_cols)
        title = "s.title" if join and "title" in session_cols else "NULL"
        rows = con.execute(
            f"""
            SELECT m.id, m.session_id, m.role, m.content, m.timestamp, {title} AS title
            FROM messages m {join}
            WHERE {' AND '.join(where + visible)}
            ORDER BY m.id
            LIMIT ?
            """,
            (after_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def sessions_continuing_after(db_path: str, last_id: int) -> set[str]:
    """Sessions that still have user or assistant rows after last_id.

    The read batch stops at READ_BATCH rows, so the last exchange of each of
    these sessions was read incomplete.
    """
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        cols = _columns(con, "messages")
        if not {"id", "session_id", "role"} <= cols:
            return set()
        where = ["m.id > ?", "m.role IN ('user', 'assistant')"]
        if "active" in cols:
            where.append("COALESCE(m.active, 1) = 1")
        join, visible = _session_join(_columns(con, "sessions"))
        rows = con.execute(
            f"SELECT DISTINCT m.session_id FROM messages m {join} WHERE {' AND '.join(where + visible)}",
            (last_id,),
        ).fetchall()
        return {row[0] for row in rows}
    finally:
        con.close()


def read_exchange_rows(con: sqlite3.Connection, session_id: str, user_id: int) -> list[dict] | None:
    """The rows of one exchange, read again to notice an edit.

    The question and every active reply before the next question of the
    session, in the shape read_messages returns. None when the question itself
    is gone (prune_stale_points removes its point).
    """
    cols = _columns(con, "messages")
    session_cols = _columns(con, "sessions")
    join, _visible = _session_join(session_cols)
    title = "s.title" if join and "title" in session_cols else "NULL"
    active = "AND COALESCE(m.active, 1) = 1" if "active" in cols else ""
    select = f"SELECT m.id, m.session_id, m.role, m.content, m.timestamp, {title} AS title FROM messages m {join}"
    question = con.execute(
        f"{select} WHERE m.id = ? AND m.session_id = ? AND m.role = 'user' {active}",
        (user_id, session_id),
    ).fetchone()
    if question is None:
        return None
    nxt = con.execute(
        f"""SELECT MIN(m.id) FROM messages m
            WHERE m.session_id = ? AND m.role = 'user' AND m.id > ? {active}""",
        (session_id, user_id),
    ).fetchone()[0]
    replies = con.execute(
        f"""{select}
            WHERE m.session_id = ? AND m.role = 'assistant' AND m.id > ? {active}
              AND (? IS NULL OR m.id < ?)
            ORDER BY m.id""",
        (session_id, user_id, nxt, nxt),
    ).fetchall()
    return [dict(question), *(dict(r) for r in replies)]


def build_exchanges(rows: list[dict], now: float, settle_seconds: int = SETTLE_SECONDS) -> list[dict]:
    """Group rows into exchanges; mark each one closed or still open."""
    by_session: dict[str, list[dict]] = {}
    for row in rows:
        by_session.setdefault(row["session_id"], []).append(row)

    exchanges = []
    for session_id, items in by_session.items():
        current = None
        for row in items:
            content = (row.get("content") or "").strip()
            if row["role"] == "user":
                if current is not None and not current["assistant"]:
                    # A second question before any reply belongs to the same
                    # exchange: the answer that follows then covers both, and
                    # the first question is not lost when the exchange settles.
                    current["user"] = "\n".join(p for p in (current["user"], content) if p)
                    current["last_id"] = row["id"]
                    current["last_ts"] = float(row["timestamp"] or 0)
                    continue
                if current is not None:
                    current["closed"] = True
                    exchanges.append(current)
                current = {
                    "session_id": session_id,
                    "title": row.get("title") or "",
                    "user_id": row["id"],
                    "user": content,
                    "assistant": [],
                    "last_id": row["id"],
                    "last_ts": float(row["timestamp"] or 0),
                    "closed": False,
                }
            elif current is not None and content:
                current["assistant"].append(content)
                current["last_id"] = row["id"]
                current["last_ts"] = float(row["timestamp"] or 0)
        if current is not None:
            current["closed"] = now - current["last_ts"] >= settle_seconds
            exchanges.append(current)
    exchanges.sort(key=lambda e: e["user_id"])
    return exchanges


def exchange_text(exchange: dict) -> str:
    user = _clip(redact(exchange["user"]), USER_CHARS)
    reply = _clip(redact("\n".join(exchange["assistant"])), ASSISTANT_CHARS)
    return f"User: {user}\nAssistant: {reply}"


def _payload(exchange: dict, text: str) -> dict:
    return {
        "text": text,
        "title": redact(exchange["title"] or "") or "(untitled session)",
        "source": "session",
        "session_id": exchange["session_id"],
        "user_message_id": exchange["user_id"],
        "last_message_id": exchange["last_id"],
        "timestamp": datetime.fromtimestamp(exchange["last_ts"], timezone.utc).isoformat(),
        "indexed_at": datetime.now(timezone.utc).isoformat(),
    }


async def _index_exchange(qdrant: AsyncQdrantClient, key: str, exchange: dict, text: str) -> None:
    """Embed one exchange and upsert its point."""
    dense = await get_embedding(text)
    sparse = get_sparse_embedding(text)
    await qdrant.upsert(
        collection_name=SESSION_COLLECTION,
        points=[PointStruct(id=key, vector={"dense": dense, "sparse": sparse}, payload=_payload(exchange, text))],
        wait=True,
    )


async def _prune_page(qdrant: AsyncQdrantClient, con: sqlite3.Connection, points: list,
                   join: str, conditions: str, title: str) -> int:
    """Delete the stale points of one scroll page; rewrite titles that changed."""
    wanted = []
    for record in points:
        payload = record.payload or {}
        user_id, session_id = payload.get("user_message_id"), payload.get("session_id")
        if isinstance(user_id, int) and isinstance(session_id, str):
            wanted.append((record.id, user_id, session_id, payload.get("title")))
    current: dict[int, sqlite3.Row] = {}
    for start in range(0, len(wanted), _PRUNE_CHUNK):
        chunk = [w[1] for w in wanted[start:start + _PRUNE_CHUNK]]
        marks = ",".join("?" * len(chunk))
        for row in con.execute(
            f"""SELECT m.id, m.session_id, {title} AS title FROM messages m {join}
                WHERE m.id IN ({marks}) AND {conditions}""",
            chunk,
        ):
            current[row["id"]] = row
    stale = []
    for key, user_id, session_id, stored_title in wanted:
        row = current.get(user_id)
        if row is None or row["session_id"] != session_id:
            stale.append(key)
            continue
        fresh = redact(row["title"] or "") or "(untitled session)"
        if stored_title != fresh:
            await qdrant.set_payload(
                collection_name=SESSION_COLLECTION, payload={"title": fresh}, points=[key], wait=True
            )
    if stale:
        await qdrant.delete(collection_name=SESSION_COLLECTION, points_selector=stale, wait=True)
    return len(stale)


async def prune_stale_points(qdrant: AsyncQdrantClient, db_path: str) -> int:
    """Delete points whose question or session is no longer in view.

    The collection only ever grew, so a conversation deleted, rewound, hidden
    or archived in Hermes stayed searchable for ever. Each run walks the
    collection and deletes every point whose question row is gone or rewound
    (neither active nor compaction-archived, the rule Hermes' own search
    uses) or whose session is gone or out of view (see _session_join). A
    title that changed in state.db is rewritten, redacted. Returns the number
    of points deleted.
    """
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        cols = _columns(con, "messages")
        session_cols = _columns(con, "sessions")
        join, visible = _session_join(session_cols)
        if not {"id", "session_id", "role"} <= cols or not join:
            # Without the sessions table there is nothing to check a point
            # against; deleting on a guess would be worse than keeping it.
            logger.warning("Session index: unexpected schema, not pruning")
            return 0
        row_visible = ""
        if "active" in cols:
            row_visible = "COALESCE(m.active, 1) = 1"
            if "compacted" in cols:
                row_visible = f"({row_visible} OR COALESCE(m.compacted, 0) = 1)"
        conditions = " AND ".join(filter(None, ["m.role = 'user'", row_visible] + visible))
        title = "s.title" if "title" in session_cols else "NULL"
        deleted = 0
        offset = None
        while True:
            points, offset = await qdrant.scroll(
                collection_name=SESSION_COLLECTION,
                limit=PRUNE_PAGE,
                offset=offset,
                with_payload=["session_id", "user_message_id", "title"],
                with_vectors=False,
            )
            if points:
                deleted += await _prune_page(qdrant, con, points, join, conditions, title)
            if offset is None:
                break
        return deleted
    finally:
        con.close()


async def recheck_recent_exchanges(qdrant: AsyncQdrantClient, state: dict, now: float) -> tuple[int, int]:
    """Re-index the recently indexed exchanges whose rows changed since.

    The checkpoint only moves forward, so a reply edited after its exchange
    was indexed is never read again. The most recent exchanges (RECHECK_MAX)
    are read again each run: an edited one is embedded and upserted again,
    one that lost every reply is removed. Returns (reindexed, removed).
    """
    recent = state["recent"]
    if not recent:
        return 0, 0
    reindexed = removed = 0
    con = sqlite3.connect(f"file:{STATE_DB_PATH}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        for key, entry in list(recent.items()):
            if not (isinstance(entry, dict) and isinstance(entry.get("user_id"), int)
                    and isinstance(entry.get("session_id"), str) and isinstance(entry.get("digest"), str)):
                recent.pop(key)
                continue
            rows = read_exchange_rows(con, entry["session_id"], entry["user_id"])
            if rows is None:
                continue  # the question is gone: prune_stale_points removes the point
            exchange = build_exchanges(rows, now, settle_seconds=0)[0]
            if not exchange["assistant"]:
                await qdrant.delete(collection_name=SESSION_COLLECTION, points_selector=[key], wait=True)
                recent.pop(key)
                removed += 1
                continue
            text = exchange_text(exchange)
            digest = hashlib.sha256(text.encode()).hexdigest()[:16]
            if digest == entry["digest"]:
                continue
            if reindexed >= MAX_EXCHANGES_PER_RUN:
                break  # the rest waits for the next run
            await _index_exchange(qdrant, key, exchange, text)
            entry["digest"] = digest
            state["open"][key] = digest
            reindexed += 1
    finally:
        con.close()
    return reindexed, removed


async def index_sessions(qdrant: AsyncQdrantClient, now: float | None = None) -> dict:
    """ARQ job body: index closed exchanges that are new or changed."""
    if not SESSION_INDEX_ENABLED:
        return {"status": "disabled"}
    if not Path(STATE_DB_PATH).exists():
        return {"status": "no_state_db"}

    now = time.time() if now is None else now
    state = _load_state(SESSION_INDEX_STATE)
    await ensure_collection(qdrant, SESSION_COLLECTION)
    pruned = await prune_stale_points(qdrant, STATE_DB_PATH)
    reindexed, _removed = await recheck_recent_exchanges(qdrant, state, now)
    rows = read_messages(STATE_DB_PATH, state["checkpoint"], READ_BATCH)
    if not rows:
        _save_state(SESSION_INDEX_STATE, state)
        return {"status": "idle", "indexed": 0, "reindexed": reindexed, "pruned": pruned}

    exchanges = build_exchanges(rows, now)
    if len(rows) >= READ_BATCH:
        # The batch ends at rows[-1]["id"]. Every session that still has rows
        # after it was cut, whatever the id of its last row in the batch, so
        # its last exchange waits for the next run instead of being indexed
        # with a partial answer.
        cut = sessions_continuing_after(STATE_DB_PATH, rows[-1]["id"])
        last_of_session: dict[str, dict] = {}
        for ex in exchanges:  # sorted by user_id, so the last one seen is the last exchange
            last_of_session[ex["session_id"]] = ex
        for ex in last_of_session.values():
            if ex["session_id"] in cut:
                ex["closed"] = False

    indexed = skipped = 0
    open_hashes = state["open"]
    recent = state["recent"]
    waiting = []  # user ids of exchanges to read again next run

    for ex in exchanges:
        key = point_id(ex["session_id"], ex["user_id"])
        if not ex["closed"]:
            waiting.append(ex["user_id"])
            continue
        if not ex["assistant"]:
            # Settled without a reply: nothing to index yet, but the answer may
            # still arrive. Holding the checkpoint below the question lets the
            # next run attach it; past the TTL the exchange is given up.
            if now - ex["last_ts"] < ORPHAN_TTL_SECONDS:
                waiting.append(ex["user_id"])
            continue
        text = exchange_text(ex)
        digest = hashlib.sha256(text.encode()).hexdigest()[:16]
        if open_hashes.get(key) == digest:
            skipped += 1
            continue
        if indexed + reindexed >= MAX_EXCHANGES_PER_RUN:
            waiting.append(ex["user_id"])
            continue
        await _index_exchange(qdrant, key, ex, text)
        open_hashes[key] = digest
        recent[key] = {"digest": digest, "session_id": ex["session_id"], "user_id": ex["user_id"]}
        indexed += 1

    # Everything below the first exchange still waiting is done; with nothing
    # waiting, everything read is done. Exchanges above the checkpoint are read
    # again next run and skipped by their hash when unchanged.
    if waiting:
        new_checkpoint = max(state["checkpoint"], min(waiting) - 1)
    else:
        new_checkpoint = max(state["checkpoint"], rows[-1]["id"])
    keep = {point_id(ex["session_id"], ex["user_id"]) for ex in exchanges if ex["user_id"] > new_checkpoint}
    if len(recent) > RECHECK_MAX:
        newest = sorted(recent, key=lambda k: recent[k]["user_id"])[-RECHECK_MAX:]
        recent = {k: recent[k] for k in newest}
    state = {
        "checkpoint": new_checkpoint,
        "open": {k: v for k, v in open_hashes.items() if k in keep},
        "recent": recent,
    }
    _save_state(SESSION_INDEX_STATE, state)
    logger.info(
        f"Session index: {indexed} indexed, {reindexed} reindexed, {skipped} unchanged, "
        f"{pruned} pruned, checkpoint {new_checkpoint}"
    )
    return {
        "status": "ok",
        "indexed": indexed,
        "reindexed": reindexed,
        "unchanged": skipped,
        "pruned": pruned,
        "checkpoint": new_checkpoint,
    }
