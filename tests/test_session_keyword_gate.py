"""Offline tests: the [sessions] keyword layer gates on real evidence, redacts, and
renders "when" in UTC (v0.4.0, F1, F2, F11).

The layer ran an FTS5 OR-query over every word of four letters or more, so one
common word was enough to inject up to two unrelated conversations: the question
about Greenland injected two sessions that matched only "qual", a cake question
matched on "como" and "para", and a question about a dog on "nome" and "informa".
Accented words were fragmented ("groenlandia" became "groenl" + "ndia"). The
title and the FTS snippet were injected raw, so a session titled
"Homologacao api_key=sk-..." answered the question "Brasil". And "when" was
local time while the semantic layer shows UTC.
"""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts'), str(ROOT / 'docker/worker')]
from icarus import hooks  # noqa: E402
from scripts import context_enhancer as ce  # noqa: E402

# The three questions of the release evidence, and what they used to recall.
GREENLAND = "Qual é a capital da Groenlândia?"
CAKE = "Como faço para assar um bolo de cenoura?"
DOG = "Qual é o nome do cachorro? Me informa a raça?"

# Sessions that share only a function or generic word with the questions above.
UNRELATED = (
    ("qual1", "Editores", 1.0, "Qual é o melhor editor de texto para o projeto?"),
    ("qual2", "Notebooks", 2.0, "Qual notebook você recomenda para programar?"),
    ("como1", "Nginx", 3.0, "Como você faz para instalar o nginx no servidor?"),
    ("como2", "Fim de semana", 4.0, "Para onde vou no fim de semana?"),
    ("nome1", "Mirante", 5.0, "O nome do projeto Mirante está em andamento; me informa o status."),
    ("nome2", "Empresa", 6.0, "Qual é o nome da empresa?"),
)


def build_db(path, sessions, messages, fts_title=False):
    """A synthetic state.db.

    sessions: (id, title, started_at); messages: (id, session_id, role, content).
    With fts_title the FTS index also covers the session title, the layout in
    which a title-only match can reach the layer as a candidate row.
    """
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT, started_at REAL, "
                "archived INTEGER NOT NULL DEFAULT 0, auto_archived INTEGER NOT NULL DEFAULT 0, "
                "hidden INTEGER NOT NULL DEFAULT 0)")
    con.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT)")
    con.execute("CREATE VIRTUAL TABLE messages_fts USING fts5(content, title)" if fts_title
                else "CREATE VIRTUAL TABLE messages_fts USING fts5(content)")
    con.executemany("INSERT INTO sessions (id, title, started_at) VALUES (?, ?, ?)", sessions)
    titles = {sid: title for sid, title, _started in sessions}
    for mid, sid, role, content in messages:
        con.execute("INSERT INTO messages VALUES (?, ?, ?, ?)", (mid, sid, role, content))
        if fts_title:
            con.execute("INSERT INTO messages_fts (rowid, content, title) VALUES (?, ?, ?)",
                        (mid, content, titles.get(sid, "")))
        else:
            con.execute("INSERT INTO messages_fts (rowid, content) VALUES (?, ?)", (mid, content))
    con.commit()
    con.close()
    return Path(path)


def search(db, query, current="current", top_k=5):
    with patch.object(hooks, "_resolve_state_db", return_value=db):
        return hooks._search_sessions(query, current, top_k=top_k)


class _RecordingCursor:
    """A sqlite3 cursor that records its statements and returns no rows."""

    def __init__(self, statements):
        self.statements = statements

    def execute(self, sql, params=()):
        self.statements.append((sql, params))
        return self

    def __iter__(self):
        return iter(())

    def fetchall(self):
        return []


class _RecordingConnection:
    def __init__(self, statements):
        self.statements = statements

    def cursor(self):
        return _RecordingCursor(self.statements)

    def close(self):
        pass


def fts_query_for(query):
    """The tokens _search_sessions builds its FTS5 query from."""
    statements = []
    with patch.object(hooks, "_resolve_state_db", return_value=ROOT / "state.db"), \
         patch("sqlite3.connect", lambda *a, **k: _RecordingConnection(statements)):
        hooks._search_sessions(query)
    params = next(p for sql, p in statements if "MATCH ?" in sql)
    return params[0].split(" OR ")


class _DbTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        # The word lists are resolved once per process; a test that patches the
        # retriever must not leak its list into the next one.
        self.addCleanup(setattr, hooks, "_session_words_cache", None)
        hooks._session_words_cache = None

    def db(self, sessions, messages, fts_title=False, name="state.db"):
        return build_db(self.tmp / name, sessions, messages, fts_title=fts_title)

    def unrelated_db(self):
        sessions = [(sid, title, started) for sid, title, started, _body in UNRELATED]
        messages = [(i + 1, sid, "user", body)
                    for i, (sid, _title, _started, body) in enumerate(UNRELATED)]
        return self.db(sessions, messages)


class NegativeCaseTests(_DbTestCase):
    """One common word was enough to inject up to two unrelated conversations."""

    def test_a_question_about_greenland_recalls_nothing(self):
        self.assertEqual(search(self.unrelated_db(), GREENLAND), [])

    def test_a_question_about_a_cake_recalls_nothing(self):
        self.assertEqual(search(self.unrelated_db(), CAKE), [])

    def test_a_question_about_a_dog_recalls_nothing(self):
        self.assertEqual(search(self.unrelated_db(), DOG), [])

    def test_the_same_questions_hold_without_the_fabric_retriever(self):
        db = self.unrelated_db()
        with patch.object(hooks.state, "_load_retriever", return_value=None):
            for query in (GREENLAND, CAKE, DOG):
                with self.subTest(query=query):
                    self.assertEqual(search(db, query), [])


class InstructionWordTests(_DbTestCase):
    """How to answer is not evidence: "Responda em uma frase" recalled a conversation
    about a database migration when the question was about Greenland."""

    QUESTION = ("Qual é a capital da Groenlândia e quem é o atual primeiro-ministro de lá? "
                "Responda em uma frase.")
    MIGRATION = "A migração do banco de dados continua prevista para este mês? Responda em uma frase."

    def db_with_migration(self):
        return self.db([("mig", "Migração", 1.0)], [(1, "mig", "user", self.MIGRATION)])

    def test_a_shared_instruction_is_not_evidence(self):
        self.assertEqual(search(self.db_with_migration(), self.QUESTION), [])

    def test_the_same_holds_without_the_fabric_retriever(self):
        with patch.object(hooks.state, "_load_retriever", return_value=None):
            self.assertEqual(search(self.db_with_migration(), self.QUESTION), [])

    def test_instruction_words_stay_out_of_the_fts_query(self):
        tokens = fts_query_for(self.QUESTION)
        self.assertNotIn("responda", tokens)
        self.assertNotIn("frase", tokens)
        self.assertIn("groenlandia", tokens)

    def test_the_real_question_still_recalls_its_conversation(self):
        db = self.db([("green", "Groenlândia", 1.0), ("mig", "Migração", 2.0)],
                     [(1, "green", "user", "A capital da Groenlândia é Nuuk. Responda em uma frase."),
                      (2, "mig", "user", self.MIGRATION)])
        self.assertEqual([h["session_id"] for h in search(db, self.QUESTION)], ["green"])


class AccentTests(_DbTestCase):
    def test_an_accented_word_is_not_fragmented(self):
        self.assertEqual(fts_query_for("migração"), ["migracao"])
        self.assertEqual(fts_query_for(GREENLAND), ["capital", "groenlandia"])

    def test_matching_ignores_accents_on_both_sides(self):
        db = self.db([("s1", "Groenlândia", 1.0)],
                     [(1, "s1", "user", "A capital da Groenlândia é Nuuk.")])
        for query in (GREENLAND, "qual a capital da groenlandia"):
            with self.subTest(query=query):
                self.assertEqual([h["session_id"] for h in search(db, query)], ["s1"])


class GateTests(_DbTestCase):
    def test_a_session_sharing_a_real_content_word_is_still_recalled(self):
        db = self.db([("s1", "Receita", 1.0)],
                     [(1, "s1", "user", "A receita do bolo de cenoura leva três ovos.")])
        hits = search(db, CAKE)
        self.assertEqual([h["session_id"] for h in hits], ["s1"])
        self.assertEqual(hits[0]["title"], "Receita")

    def test_a_title_only_match_is_not_evidence(self):
        db = self.db([("title-only", "Groenlândia", 1.0), ("body", "Nuuk", 2.0)],
                     [(1, "title-only", "user", "Conversa sobre outro assunto."),
                      (2, "body", "user", "A capital da Groenlândia é Nuuk.")],
                     fts_title=True)
        self.assertEqual([h["session_id"] for h in search(db, GREENLAND)], ["body"])

    def test_a_longer_query_needs_two_content_words(self):
        query = "Como faço backup do servidor restic noturno?"
        db = self.db([("one", "Um", 1.0), ("two", "Dois", 2.0)],
                     [(1, "one", "user", "O backup foi feito ontem."),
                      (2, "two", "user", "O backup do restic roda no servidor.")])
        self.assertEqual([h["session_id"] for h in search(db, query)], ["two"])

    def test_the_gate_does_not_depend_on_the_corpus(self):
        query = "Como faço backup do servidor restic noturno?"
        target = [(1, "target", "user", "O backup do restic roda no servidor.")]
        noise_sessions = [(f"noise{i}", f"Ruído {i}", float(i)) for i in range(1, 11)]
        noise_messages = [(i + 1, f"noise{i}", "user", f"O backup do projeto {i} foi revisado.")
                          for i in range(1, 11)]
        alone = self.db([("target", "Alvo", 1.0)], target, name="alone.db")
        crowded = self.db([("target", "Alvo", 1.0)] + noise_sessions, target + noise_messages,
                          name="crowded.db")
        self.assertEqual([h["session_id"] for h in search(alone, query)], ["target"])
        self.assertEqual([h["session_id"] for h in search(crowded, query)], ["target"])

    def test_the_current_session_is_excluded_and_top_k_is_respected(self):
        ids = ("a", "b", "c", "current")
        db = self.db([(sid, sid, float(i)) for i, sid in enumerate(ids)],
                     [(i + 1, sid, "user", "O backup do restic roda no servidor.")
                      for i, sid in enumerate(ids)])
        hits = search(db, "backup restic servidor", current="current", top_k=2)
        self.assertEqual(len(hits), 2)
        self.assertEqual(len({h["session_id"] for h in hits}), 2)
        self.assertNotIn("current", [h["session_id"] for h in hits])


class RedactionTests(_DbTestCase):
    SECRET = "sk-teste1234567890abcdefgh"

    def secret_db(self):
        return self.db([("s1", f"Homologação api_key={self.SECRET}", 1.0)],
                       [(1, "s1", "user", f"Homologação no Brasil usando api_key={self.SECRET}")])

    def test_secrets_in_title_and_body_never_leave_the_layer(self):
        hits = search(self.secret_db(), "Brasil")
        self.assertEqual([h["session_id"] for h in hits], ["s1"])
        self.assertNotIn(self.SECRET, json.dumps(hits, ensure_ascii=False))
        self.assertIn("[REDACTED]", hits[0]["title"])
        self.assertIn("[REDACTED]", hits[0]["snippet"])

    def test_the_configured_path_is_tried_first_and_the_module_is_cached(self):
        stub = self.tmp / "redaction_stub.py"
        stub.write_text("def redact(text):\n    return 'stub:' + text\n", encoding="utf-8")
        saved = sys.modules.pop(hooks._REDACTION_MODULE, None)

        def restore():
            sys.modules.pop(hooks._REDACTION_MODULE, None)
            if saved is not None:
                sys.modules[hooks._REDACTION_MODULE] = saved

        self.addCleanup(restore)
        with patch.dict(os.environ, {"ICARUS_REDACTION_PATH": str(stub)}):
            redact = hooks._load_redaction()
            self.assertEqual(redact("x"), "stub:x")
            self.assertIs(hooks._load_redaction(), redact)
            self.assertIn(hooks._REDACTION_MODULE, sys.modules)

    def test_the_layer_returns_nothing_when_redaction_cannot_be_loaded(self):
        db = self.secret_db()
        with patch.object(hooks, "_load_redaction", return_value=None), \
             patch.object(hooks, "_redaction_warned", False):
            with self.assertLogs("icarus.hooks", level="WARNING") as logs:
                self.assertEqual(search(db, "Brasil"), [])
                self.assertEqual(search(db, "Brasil"), [])
        warnings = [r.getMessage() for r in logs.records if "redaction" in r.getMessage()]
        self.assertEqual(len(warnings), 1)


class UtcWhenTests(_DbTestCase):
    STARTED_AT = 1767225600.0  # 2026-01-01 00:00:00 UTC
    EXPECTED = "2026-01-01 00:00"

    def test_keyword_and_semantic_when_agree_in_utc(self):
        db = self.db([("s1", "Brasil", self.STARTED_AT)],
                     [(1, "s1", "user", "Homologação no Brasil")])
        keyword = search(db, "Brasil")[0]["when"]

        response = Mock(status_code=200)
        response.raise_for_status = Mock()
        response.json.return_value = {"result": {"points": [{
            "id": "p", "score": 0.8,
            "payload": {
                "session_id": "s1", "title": "Brasil",
                "timestamp": datetime.fromtimestamp(self.STARTED_AT, timezone.utc).isoformat(),
                "text": "User: Homologação no Brasil"}}]}}
        with patch.object(ce.requests, "post", return_value=response):
            semantic = ce.search_sessions_semantic(
                [0.1], exclude_session_id="now", top_k=2)[0]["when"]

        self.assertEqual(keyword, self.EXPECTED)
        self.assertEqual(semantic, self.EXPECTED)
        local = datetime.fromtimestamp(self.STARTED_AT).strftime("%Y-%m-%d %H:%M")
        if local != self.EXPECTED:  # a machine west of UTC would have rendered this
            self.assertNotEqual(keyword, local)


if __name__ == "__main__":
    unittest.main()
