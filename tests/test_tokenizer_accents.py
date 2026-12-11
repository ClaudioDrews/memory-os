"""Offline tests: the tokenizer keeps whole accented words (v0.4.0, F1).

"[a-z0-9]+" split "migração" into "migra" and "o". In the fact layer that
fragment was all that was left of an accented word, and the FTS5 index
stores "migracao", so a question about the migration found nothing.
"""
import sqlite3
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts'), str(ROOT / 'docker/worker')]
from icarus import hooks, state  # noqa: E402


class TokenizerTests(unittest.TestCase):
    def test_accented_words_stay_whole_and_folded(self):
        self.assertEqual(hooks._tokenize("A migração do banco"), {"migracao", "banco"})
        self.assertNotIn("migra", hooks._tokenize("migração"))

    def test_first_appearance_order_keeps_whole_words(self):
        # "e" is not in the tokenizer's small English stopword list; the layers
        # drop it by length, as they always did.
        self.assertEqual(hooks._ordered_tokens("Migração do banco, migração e dados"),
                         ["migracao", "banco", "e", "dados"])

    def test_ascii_text_is_unchanged(self):
        text = "Where does the nightly backup write?"
        self.assertEqual(hooks._tokenize(text), {"where", "does", "nightly", "backup", "write"})


class FactLayerTests(unittest.TestCase):
    def make_db(self, path, content):
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE facts (fact_id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "content TEXT NOT NULL UNIQUE, tags TEXT DEFAULT '', "
                    "trust_score REAL DEFAULT 0.5)")
        con.execute("CREATE VIRTUAL TABLE facts_fts USING fts5(content, tags, "
                    "content=facts, content_rowid=fact_id)")
        con.execute("INSERT INTO facts (content, trust_score) VALUES (?, 0.6)", (content,))
        con.execute("INSERT INTO facts_fts (rowid, content, tags) "
                    "SELECT fact_id, content, tags FROM facts")
        con.commit()
        con.close()

    def test_an_accented_question_finds_the_fact(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            db = home / 'memory_store.db'
            self.make_db(db, 'Ana decidiu adiar a migração para PostgreSQL 17 para janeiro.')
            with patch.object(state, 'hermes_home', return_value=home):
                hits = hooks._search_facts("Como ficou a migração do banco de dados?", top_k=3)
        self.assertEqual(len(hits), 1)
        self.assertIn("PostgreSQL 17", hits[0])


if __name__ == '__main__':
    unittest.main()
