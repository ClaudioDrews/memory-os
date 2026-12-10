#!/usr/bin/env python3
"""Memory OS — Database Setup Script

Creates the SQLite databases and schemas required by the Icarus plugin.
Run this once during initial installation, or after deleting the databases.

Usage:
    python setup_db.py                          # uses default paths
    python setup_db.py --state-db /custom/path/state.db
    python setup_db.py --memory-db /custom/path/memory_store.db
    python setup_db.py --dry-run                # print SQL without executing

Environment variables:
    STATE_DB_PATH      — path to state.db (default: ~/.hermes/state.db)
    MEMORY_STORE_PATH  — path to memory_store.db (default: ~/.hermes/memory_store.db)
"""

import argparse
import os
import sqlite3
import sys
from pathlib import Path


# ── Default paths (profile-aware) ─────────────────────────────────────────
# Honor HERMES_HOME when set (Hermes sets it to <root>/profiles/<name> for a
# non-default profile) so setup_db creates per-profile databases.
DEFAULT_HERMES_HOME = Path(os.environ.get("HERMES_HOME", "").strip() or (Path.home() / ".hermes")).expanduser()
DEFAULT_STATE_DB = DEFAULT_HERMES_HOME / "state.db"
DEFAULT_MEMORY_DB = DEFAULT_HERMES_HOME / "memory_store.db"


# ── Schema: state.db ───────────────────────────────────────────────────────

# Only Memory OS's own tables. Hermes creates and migrates its session schema
# (sessions, messages, FTS indexes, schema_version...) itself; a copy of an
# older version of that schema made Hermes v1.0 refuse the file
# ("no such index: idx_messages_session") when it did not exist yet.
STATE_SCHEMA = """
-- Lineage — which chunks an answer was built from (context_enhancer)
CREATE TABLE IF NOT EXISTS lineage (
    lineage_id TEXT PRIMARY KEY,
    session_id TEXT,
    query TEXT,
    retrieved_chunk_ids TEXT,
    generation_model TEXT,
    generation_context_hash TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Reflection budget — rate-limiting for micro-reflections
CREATE TABLE IF NOT EXISTS reflection_budget (
    hour_window TEXT PRIMARY KEY,
    count INTEGER DEFAULT 0,
    tokens_used INTEGER DEFAULT 0
);
"""

# ── Schema: memory_store.db ────────────────────────────────────────────────

MEMORY_SCHEMA = """
-- Entities — named entities extracted from facts
CREATE TABLE IF NOT EXISTS entities (
    entity_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    entity_type TEXT DEFAULT 'unknown',
    aliases     TEXT DEFAULT '',
    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Facts — durable structured memory with trust scoring
CREATE TABLE IF NOT EXISTS facts (
    fact_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    content         TEXT NOT NULL UNIQUE,
    category        TEXT DEFAULT 'general',
    tags            TEXT DEFAULT '',
    trust_score     REAL DEFAULT 0.5,
    retrieval_count INTEGER DEFAULT 0,
    helpful_count   INTEGER DEFAULT 0,
    created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    hrr_vector      BLOB
);

-- Fact-entity junction (many-to-many)
CREATE TABLE IF NOT EXISTS fact_entities (
    fact_id   INTEGER REFERENCES facts(fact_id),
    entity_id INTEGER REFERENCES entities(entity_id),
    PRIMARY KEY (fact_id, entity_id)
);

-- FTS5 full-text search over facts
CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts
    USING fts5(content, tags, content=facts, content_rowid=fact_id);

-- Memory banks — algebraically composable fact groups (HRR vectors)
CREATE TABLE IF NOT EXISTS memory_banks (
    bank_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    bank_name  TEXT NOT NULL UNIQUE,
    vector     BLOB NOT NULL,
    dim        INTEGER NOT NULL,
    fact_count INTEGER DEFAULT 0,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""


def create_database(db_path: Path, schema: str, dry_run: bool = False) -> bool:
    """Create database and execute schema. Returns True on success."""
    print(f"\n📘 Database: {db_path}")

    if dry_run:
        print("   [DRY-RUN] Would execute schema:")
        for line in schema.strip().split("\n"):
            if line.strip():
                print(f"   {line.strip()[:100]}")
        return True

    db_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        conn = sqlite3.connect(str(db_path))
        conn.executescript(schema)
        conn.commit()
        conn.close()
        print(f"   ✅ Created ({db_path.stat().st_size:,} bytes)")

        # Verify tables
        conn = sqlite3.connect(str(db_path))
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        conn.close()
        print(f"   📋 Tables: {', '.join(t[0] for t in tables)}")
        return True

    except sqlite3.Error as e:
        print(f"   ❌ Error: {e}", file=sys.stderr)
        return False


def main():
    parser = argparse.ArgumentParser(
        description="Memory OS — Database Setup"
    )
    parser.add_argument(
        "--state-db",
        default=os.environ.get(
            "STATE_DB_PATH", str(DEFAULT_STATE_DB)
        ),
        help=f"Path to state.db (default: {DEFAULT_STATE_DB})",
    )
    parser.add_argument(
        "--memory-db",
        default=os.environ.get(
            "MEMORY_STORE_PATH", str(DEFAULT_MEMORY_DB)
        ),
        help=f"Path to memory_store.db (default: {DEFAULT_MEMORY_DB})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print SQL without executing",
    )
    args = parser.parse_args()

    state_path = Path(args.state_db)
    memory_path = Path(args.memory_db)

    print("🧠 Memory OS — Database Setup")
    print(f"   Hermes home: {DEFAULT_HERMES_HOME}")
    print(f"   State DB:    {state_path}")
    print(f"   Memory DB:   {memory_path}")

    if args.dry_run:
        print("\n⚠️  DRY-RUN mode — no changes will be made.\n")

    # ── Create state.db ──
    ok_state = create_database(state_path, STATE_SCHEMA, args.dry_run)

    # ── Create memory_store.db ──
    ok_memory = create_database(memory_path, MEMORY_SCHEMA, args.dry_run)

    # ── Summary ──
    print()
    if args.dry_run:
        print("🏁 Dry-run complete. Run without --dry-run to apply.")
    elif ok_state and ok_memory:
        print("✅ Both databases created successfully.")
        print()
        print("   Next steps:")
        print(f"   1. Ensure Qdrant is running: docker compose up -d qdrant")
        print(f"   2. Create the Qdrant collection:")
        print(f"      python scripts/bulk_wiki_ingest.py   (creates collection automatically)")
        print(f"      OR manually:")
        print(f"      curl -X PUT http://localhost:6333/collections/knowledge_base \\")
        print(f"           -H 'Content-Type: application/json' \\")
        print(f"           -d '{{\"vectors\":{{\"dense\":{{\"size\":4096,\"distance\":\"Cosine\"}}}},\"sparse_vectors\":{{\"sparse\":{{}}}}}}'")
        sys.exit(0)
    else:
        print("❌ Some databases failed to create. Check errors above.")
        sys.exit(1)


if __name__ == "__main__":
    main()
