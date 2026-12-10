"""setup_db must not create Hermes' own session tables (v0.4.0).

Up to v0.3.1 it created sessions, messages and FTS tables with an old schema
when state.db did not exist yet, and Hermes v1.0 then refused the file
("no such index: idx_messages_session").
"""
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'setup'))
import setup_db  # noqa: E402


class StateSchemaTests(unittest.TestCase):
    def test_only_memory_os_tables_are_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp, 'state.db')
            self.assertTrue(setup_db.create_database(db, setup_db.STATE_SCHEMA))
            tables = {r[0] for r in sqlite3.connect(db).execute("select name from sqlite_master where type='table'")}
        self.assertEqual(tables, {'lineage', 'reflection_budget'})

    def test_existing_hermes_tables_are_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp, 'state.db')
            con = sqlite3.connect(db)
            con.execute('CREATE TABLE messages (id INTEGER PRIMARY KEY, body TEXT)')
            con.execute("INSERT INTO messages (body) VALUES ('kept')")
            con.commit(); con.close()
            setup_db.create_database(db, setup_db.STATE_SCHEMA)
            con = sqlite3.connect(db)
            self.assertEqual(con.execute('select body from messages').fetchone()[0], 'kept')
            self.assertEqual([r[1] for r in con.execute('pragma table_info(messages)')], ['id', 'body'])


if __name__ == '__main__':
    unittest.main()
