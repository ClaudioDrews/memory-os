"""Offline tests for semantic recall over past conversations (v0.4.0).

The worker indexes Hermes conversations (state.db) into a Qdrant collection;
Icarus searches it with the same query embedding it uses for the wiki.
"""
import os
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts'), str(ROOT / 'docker/worker')]
from tasks import session_index as si  # noqa: E402
from icarus import hooks  # noqa: E402
from scripts import context_enhancer as ce  # noqa: E402

NOW = 1_800_000_000.0


def make_state_db(path, rows, with_active=True):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT)")
    active = ", active INTEGER NOT NULL DEFAULT 1" if with_active else ""
    con.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, "
        f"role TEXT, content TEXT, tool_calls TEXT, timestamp REAL{active})"
    )
    con.executemany("INSERT OR IGNORE INTO sessions VALUES (?, ?)",
                    {(r[0], f"title {r[0]}") for r in rows})
    for r in rows:
        if with_active:
            con.execute("INSERT INTO messages (session_id, role, content, timestamp, active) "
                        "VALUES (?, ?, ?, ?, ?)", r if len(r) == 5 else (*r, 1))
        else:
            con.execute("INSERT INTO messages (session_id, role, content, timestamp) "
                        "VALUES (?, ?, ?, ?)", r[:4])
    con.commit()
    con.close()


def add_rows(path, rows):
    con = sqlite3.connect(path)
    for r in rows:
        con.execute("INSERT INTO messages (session_id, role, content, timestamp, active) "
                    "VALUES (?, ?, ?, ?, ?)", r if len(r) == 5 else (*r, 1))
    con.commit()
    con.close()


def add_session_flags(path):
    """Hermes' session flags: archived, auto_archived (the idle sweep), hidden."""
    con = sqlite3.connect(path)
    for column in ("archived", "auto_archived", "hidden"):
        con.execute(f"ALTER TABLE sessions ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
    con.commit()
    con.close()


class ExchangeTests(unittest.TestCase):
    def test_user_message_and_replies_form_one_exchange(self):
        rows = [
            {"id": 1, "session_id": "s", "role": "user", "content": "q1", "timestamp": 10, "title": "t"},
            {"id": 2, "session_id": "s", "role": "assistant", "content": "", "timestamp": 11, "title": "t"},
            {"id": 3, "session_id": "s", "role": "assistant", "content": "a1", "timestamp": 12, "title": "t"},
            {"id": 4, "session_id": "s", "role": "user", "content": "q2", "timestamp": NOW - 5, "title": "t"},
            {"id": 5, "session_id": "s", "role": "assistant", "content": "a2", "timestamp": NOW - 4, "title": "t"},
        ]
        ex = si.build_exchanges(rows, NOW, settle_seconds=600)
        self.assertEqual([e["user_id"] for e in ex], [1, 4])
        self.assertEqual(ex[0]["assistant"], ["a1"])  # tool-call-only turn (no text) dropped
        self.assertTrue(ex[0]["closed"])   # a later user message closes it
        self.assertFalse(ex[1]["closed"])  # last exchange, still recent
        self.assertEqual(si.exchange_text(ex[0]), "User: q1\nAssistant: a1")

    def test_secrets_are_redacted(self):
        text = si.redact("key sk-or-v1-abcdefghijklmnopqrstuv and OPENROUTER_API_KEY=abcd1234efgh "
                         "and ghp_" + "a" * 30 + " and Bearer abcdefghijklmnopqrstu")
        self.assertNotIn("abcdefghijklmnopqrstuv", text)
        self.assertNotIn("abcd1234efgh", text)
        self.assertNotIn("a" * 30, text)
        self.assertIn("OPENROUTER_API_KEY=[REDACTED]", text)

    def test_more_secret_formats_are_redacted(self):
        cases = {
            "senha=minhasenha123": "senha=[REDACTED]",
            "SENHA=segredo12345": "SENHA=[REDACTED]",
            "chave=segredo12345": "chave=[REDACTED]",
            "apikey=abcd1234efgh": "apikey=[REDACTED]",
            "api-key=abcd1234efgh": "api-key=[REDACTED]",
            "APIKEY=abcd1234efgh": "APIKEY=[REDACTED]",
            "PASSWORD='abc123'": "PASSWORD=[REDACTED]",
            'PASSWORD="correct horse battery"': "PASSWORD=[REDACTED]",
            "glpat-abcdefghijklmnopqrst": "[REDACTED]",
            "npm_abcdefghijklmnopqrstuvwxyz1234567890": "[REDACTED]",
            "sk_live_abcdefghijklmnopqrstuvwx": "[REDACTED]",
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0."
            "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk": "[REDACTED]",
            "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY": "[REDACTED]",
            "https://api.exemplo.com/v1?key=ABCDEFGH12345678": "https://api.exemplo.com/v1?key=[REDACTED]",
            "Bearer abc+def/ghi=abcdefghijklmnop": "[REDACTED]",
        }
        for secret, expected in cases.items():
            self.assertEqual(si.redact(secret), expected, secret)

    def test_words_that_only_look_like_secret_names_are_kept(self):
        self.assertEqual(si.redact("monkey=banana123"), "monkey=banana123")
        self.assertEqual(si.redact("keystone=abcd1234"), "keystone=abcd1234")

    def test_pem_block_without_end_does_not_swallow_the_conversation(self):
        text = ("-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvv\n"
                "the rest of this sentence is ordinary prose, not a key\n"
                "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQ==\n"
                "-----END OPENSSH PRIVATE KEY-----\n"
                "e a conversa continua depois do bloco")
        out = si.redact(text)
        self.assertNotIn("MIIEowIBAAKCAQEAvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvv", out)
        self.assertNotIn("b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQ==", out)
        self.assertIn("the rest of this sentence is ordinary prose", out)
        self.assertIn("e a conversa continua depois do bloco", out)

    def test_point_id_is_stable(self):
        self.assertEqual(si.point_id("s", 1), si.point_id("s", 1))
        self.assertNotEqual(si.point_id("s", 1), si.point_id("s", 2))


class IndexTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.db = str(root / "state.db")
        self.state_file = str(root / "memory-os-session-index.json")
        self.qdrant = AsyncMock()
        self.qdrant.scroll.return_value = ([], None)  # an empty collection
        self.embed = AsyncMock(return_value=[0.1, 0.2])
        self.patches = [
            patch.object(si, "STATE_DB_PATH", self.db),
            patch.object(si, "SESSION_INDEX_STATE", self.state_file),
            patch.object(si, "SESSION_INDEX_ENABLED", True),
            patch.object(si, "ensure_collection", AsyncMock()),
            patch.object(si, "get_embedding", self.embed),
            patch.object(si, "get_sparse_embedding", Mock(return_value={"indices": [1], "values": [1.0]})),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def upserted(self):
        return [c.kwargs["points"][0] for c in self.qdrant.upsert.await_args_list]

    async def test_closed_exchanges_are_indexed_once(self):
        make_state_db(self.db, [
            ("s1", "user", "Como configuro o backup do servidor?", NOW - 3000),
            ("s1", "assistant", "Use restic com um timer diário.", NOW - 2990),
            ("s1", "tool", "tool output never indexed", NOW - 2980),
            ("s1", "user", "E a retenção?", NOW - 2000),
            ("s1", "assistant", "Mantenha 7 diários e 4 semanais.", NOW - 1990),
        ])
        result = await si.index_sessions(self.qdrant, now=NOW)
        self.assertEqual(result["indexed"], 2)
        points = self.upserted()
        self.assertEqual(points[0].payload["source"], "session")
        self.assertEqual(points[0].payload["session_id"], "s1")
        self.assertIn("restic", points[0].payload["text"])
        self.assertNotIn("tool output", points[0].payload["text"])
        self.assertEqual(points[0].id, si.point_id("s1", 1))
        self.assertEqual(set(points[0].vector), {"dense", "sparse"})

        again = await si.index_sessions(self.qdrant, now=NOW + 60)
        self.assertEqual(again["status"], "idle")
        self.assertEqual(self.embed.await_count, 2)

    async def test_session_title_is_redacted(self):
        make_state_db(self.db, [
            ("s1", "user", "pergunta", NOW - 3000),
            ("s1", "assistant", "resposta", NOW - 2990),
        ])
        con = sqlite3.connect(self.db)
        con.execute("UPDATE sessions SET title = ? WHERE id = ?",
                    ("fix OPENROUTER_API_KEY=sk-or-v1-abcdefghijklmnopqrstuv", "s1"))
        con.commit()
        con.close()
        await si.index_sessions(self.qdrant, now=NOW)
        self.assertEqual(self.upserted()[0].payload["title"], "fix OPENROUTER_API_KEY=[REDACTED]")

    async def test_open_exchange_waits_then_is_indexed(self):
        make_state_db(self.db, [
            ("s1", "user", "pergunta antiga", NOW - 5000),
            ("s1", "assistant", "resposta antiga", NOW - 4990),
            ("s2", "user", "pergunta em andamento", NOW - 30),
            ("s2", "assistant", "resposta parcial", NOW - 20),
        ])
        first = await si.index_sessions(self.qdrant, now=NOW)
        self.assertEqual(first["indexed"], 1)
        # The reply grows before the exchange settles.
        add_rows(self.db, [("s2", "assistant", "resposta completa", NOW + 10)])
        second = await si.index_sessions(self.qdrant, now=NOW + 1000)
        self.assertEqual(second["indexed"], 1)
        self.assertEqual(second["unchanged"], 0)
        text = self.upserted()[-1].payload["text"]
        self.assertIn("resposta parcial", text)
        self.assertIn("resposta completa", text)
        third = await si.index_sessions(self.qdrant, now=NOW + 2000)
        self.assertEqual(third["status"], "idle")

    async def test_settled_exchange_without_reply_waits_for_a_late_answer(self):
        make_state_db(self.db, [("s1", "user", "pergunta sem resposta", NOW - 3000)])
        first = await si.index_sessions(self.qdrant, now=NOW)
        self.assertEqual(first["indexed"], 0)
        self.assertEqual(first["checkpoint"], 0)  # held below the question
        add_rows(self.db, [("s1", "assistant", "resposta tardia", NOW + 10)])
        second = await si.index_sessions(self.qdrant, now=NOW + 1000)
        self.assertEqual(second["indexed"], 1)
        text = self.upserted()[0].payload["text"]
        self.assertIn("pergunta sem resposta", text)
        self.assertIn("resposta tardia", text)

    async def test_two_questions_before_the_answer_form_one_exchange(self):
        make_state_db(self.db, [
            ("s1", "user", "primeira pergunta", NOW - 3000),
            ("s1", "user", "segunda pergunta", NOW - 2990),
        ])
        first = await si.index_sessions(self.qdrant, now=NOW)
        self.assertEqual(first["indexed"], 0)
        self.assertEqual(first["checkpoint"], 0)
        add_rows(self.db, [("s1", "assistant", "resposta", NOW + 10)])
        second = await si.index_sessions(self.qdrant, now=NOW + 1000)
        self.assertEqual(second["indexed"], 1)
        point = self.upserted()[0]
        self.assertEqual(point.payload["user_message_id"], 1)
        self.assertIn("primeira pergunta", point.payload["text"])
        self.assertIn("segunda pergunta", point.payload["text"])
        self.assertIn("resposta", point.payload["text"])

        # The next scheduled recheck must still see the answer to both questions.
        again = await si.index_sessions(self.qdrant, now=NOW + 1600)
        self.assertEqual(again["reindexed"], 0)
        self.qdrant.delete.assert_not_called()
        self.assertEqual(self.embed.await_count, 1)

    async def test_recheck_follows_edits_within_a_group_of_questions(self):
        make_state_db(self.db, [
            ("s1", "user", "primeira", NOW - 3000),
            ("s1", "assistant", "  ", NOW - 2990),
            ("s1", "user", "segunda", NOW - 2980),
            ("s1", "assistant", "resposta", NOW - 2970),
            ("s1", "user", "outra pergunta", NOW - 2900),
            ("s1", "assistant", "outra resposta", NOW - 2890),
        ])
        await si.index_sessions(self.qdrant, now=NOW)
        con = sqlite3.connect(self.db)
        con.execute("UPDATE messages SET content = 'editada' WHERE id = 3")
        con.commit()
        con.close()
        result = await si.index_sessions(self.qdrant, now=NOW + 60)
        self.assertEqual(result["reindexed"], 1)
        point = self.upserted()[-1]
        self.assertEqual(point.id, si.point_id("s1", 1))
        self.assertIn("editada", point.payload["text"])
        self.assertIn("resposta", point.payload["text"])
        self.assertNotIn("outra", point.payload["text"])
        self.qdrant.delete.assert_not_called()

    async def test_unanswered_exchange_is_given_up_after_the_ttl(self):
        make_state_db(self.db, [("s1", "user", "pergunta abandonada", NOW - 3000)])
        with patch.object(si, "ORPHAN_TTL_SECONDS", 1000):
            result = await si.index_sessions(self.qdrant, now=NOW)
        self.assertEqual(result["indexed"], 0)
        self.assertEqual(result["checkpoint"], 1)
        self.assertEqual((await si.index_sessions(self.qdrant, now=NOW))["status"], "idle")
        self.qdrant.upsert.assert_not_called()

    async def test_inactive_rows_are_skipped(self):
        make_state_db(self.db, [
            ("s1", "user", "kept question", NOW - 3000, 1),
            ("s1", "assistant", "compacted reply", NOW - 2990, 0),
            ("s1", "assistant", "visible reply", NOW - 2980, 1),
        ])
        await si.index_sessions(self.qdrant, now=NOW)
        text = self.upserted()[0].payload["text"]
        self.assertIn("visible reply", text)
        self.assertNotIn("compacted", text)

    async def test_schema_without_active_column(self):
        make_state_db(self.db, [
            ("s1", "user", "older Hermes question", NOW - 3000),
            ("s1", "assistant", "older Hermes answer", NOW - 2990),
        ], with_active=False)
        result = await si.index_sessions(self.qdrant, now=NOW)
        self.assertEqual(result["indexed"], 1)

    async def test_disabled_or_missing_db_does_nothing(self):
        with patch.object(si, "SESSION_INDEX_ENABLED", False):
            self.assertEqual((await si.index_sessions(self.qdrant))["status"], "disabled")
        self.assertEqual((await si.index_sessions(self.qdrant))["status"], "no_state_db")
        self.qdrant.upsert.assert_not_called()

    async def test_per_run_cap_resumes_next_run(self):
        rows = []
        for i in range(5):
            rows += [("s1", "user", f"q{i}", NOW - 9000 + i * 10), ("s1", "assistant", f"a{i}", NOW - 8995 + i * 10)]
        make_state_db(self.db, rows)
        with patch.object(si, "MAX_EXCHANGES_PER_RUN", 2):
            self.assertEqual((await si.index_sessions(self.qdrant, now=NOW))["indexed"], 2)
            self.assertEqual((await si.index_sessions(self.qdrant, now=NOW))["indexed"], 2)
            self.assertEqual((await si.index_sessions(self.qdrant, now=NOW))["indexed"], 1)
            self.assertEqual((await si.index_sessions(self.qdrant, now=NOW))["status"], "idle")
        self.assertEqual(len({p.id for p in self.upserted()}), 5)

    async def test_batch_cut_inside_an_exchange_keeps_the_final_reply(self):
        # Session "a" is cut by the batch in the middle of its second exchange;
        # session "b" owns the last row of the batch, so the cut exchange's
        # last id is not the batch's last id.
        make_state_db(self.db, [
            ("a", "user", "q1", NOW - 9000),
            ("a", "assistant", "a1", NOW - 8995),
            ("a", "user", "q2", NOW - 8990),
            ("a", "assistant", "resposta parcial", NOW - 8985),
            ("b", "user", "outra pergunta", NOW - 8980),
            ("a", "assistant", "resposta final", NOW - 8975),
        ])
        with patch.object(si, "READ_BATCH", 5):
            first = await si.index_sessions(self.qdrant, now=NOW)
            self.assertEqual(first["indexed"], 1)  # the cut exchange waits
            self.assertEqual(first["checkpoint"], 2)
            second = await si.index_sessions(self.qdrant, now=NOW)
        self.assertEqual(second["indexed"], 1)
        texts = {p.payload["user_message_id"]: p.payload["text"] for p in self.upserted()}
        self.assertEqual(sorted(texts), [1, 3])
        self.assertIn("resposta parcial", texts[3])
        self.assertIn("resposta final", texts[3])

    async def test_batch_boundary_does_not_cut_an_exchange(self):
        rows = []
        for i in range(3):
            rows += [("s1", "user", f"q{i}", NOW - 9000 + i * 10),
                     ("s1", "assistant", f"a{i}", NOW - 8995 + i * 10),
                     ("s1", "assistant", f"b{i}", NOW - 8994 + i * 10)]
        make_state_db(self.db, rows)
        with patch.object(si, "READ_BATCH", 5):  # cuts the second exchange after its first reply
            while (await si.index_sessions(self.qdrant, now=NOW))["status"] != "idle":
                pass
        texts = {p.payload["user_message_id"]: p.payload["text"] for p in self.upserted()}
        self.assertEqual(sorted(texts), [1, 4, 7])
        self.assertIn("b1", texts[4])

    async def test_hidden_and_archived_sessions_are_not_indexed(self):
        make_state_db(self.db, [
            ("s1", "user", "pergunta visível", NOW - 3000),
            ("s1", "assistant", "resposta visível", NOW - 2990),
            ("s2", "user", "pergunta arquivada", NOW - 3000),
            ("s2", "assistant", "resposta arquivada", NOW - 2990),
            ("s3", "user", "pergunta oculta", NOW - 3000),
            ("s3", "assistant", "resposta oculta", NOW - 2990),
            ("s4", "user", "pergunta varrida", NOW - 3000),
            ("s4", "assistant", "resposta varrida", NOW - 2990),
        ])
        add_session_flags(self.db)
        con = sqlite3.connect(self.db)
        con.execute("UPDATE sessions SET archived = 1 WHERE id = 's2'")
        con.execute("UPDATE sessions SET hidden = 1 WHERE id = 's3'")
        con.execute("UPDATE sessions SET archived = 1, auto_archived = 1 WHERE id = 's4'")
        con.commit()
        con.close()
        result = await si.index_sessions(self.qdrant, now=NOW)
        # s4 was archived by the idle sweep, which the next resume undoes.
        self.assertEqual(result["indexed"], 2)
        self.assertEqual({p.payload["session_id"] for p in self.upserted()}, {"s1", "s4"})

    async def test_points_of_sessions_out_of_view_are_pruned(self):
        make_state_db(self.db, [
            ("kept", "user", "pergunta mantida", NOW - 3000),
            ("kept", "assistant", "resposta mantida", NOW - 2990),
            ("gone", "user", "pergunta apagada", NOW - 3000),
            ("gone", "assistant", "resposta apagada", NOW - 2990),
            ("archived", "user", "pergunta arquivada", NOW - 3000),
            ("archived", "assistant", "resposta arquivada", NOW - 2990),
            ("hidden", "user", "pergunta oculta", NOW - 3000),
            ("hidden", "assistant", "resposta oculta", NOW - 2990),
        ])
        add_session_flags(self.db)
        await si.index_sessions(self.qdrant, now=NOW)
        points = {p.payload["session_id"]: p for p in self.upserted()}
        self.assertEqual(set(points), {"kept", "gone", "archived", "hidden"})
        con = sqlite3.connect(self.db)
        con.execute("DELETE FROM messages WHERE session_id = 'gone'")
        con.execute("DELETE FROM sessions WHERE id = 'gone'")
        con.execute("UPDATE sessions SET archived = 1 WHERE id = 'archived'")
        con.execute("UPDATE sessions SET hidden = 1 WHERE id = 'hidden'")
        con.commit()
        con.close()
        self.qdrant.scroll.return_value = ([Mock(id=p.id, payload=p.payload) for p in points.values()], None)
        result = await si.index_sessions(self.qdrant, now=NOW + 60)
        self.assertEqual(result["status"], "idle")
        self.assertEqual(result["pruned"], 3)
        deleted = self.qdrant.delete.await_args.kwargs["points_selector"]
        self.assertEqual(set(deleted), {points[s].id for s in ("gone", "archived", "hidden")})
        self.qdrant.set_payload.assert_not_called()

    async def test_compacted_question_keeps_its_point_a_rewound_one_loses_it(self):
        make_state_db(self.db, [
            ("compacted", "user", "pergunta compactada", NOW - 3000),
            ("compacted", "assistant", "resposta compactada", NOW - 2990),
            ("rewound", "user", "pergunta rebobinada", NOW - 3000),
            ("rewound", "assistant", "resposta rebobinada", NOW - 2990),
        ])
        con = sqlite3.connect(self.db)
        con.execute("ALTER TABLE messages ADD COLUMN compacted INTEGER NOT NULL DEFAULT 0")
        con.commit()
        con.close()
        await si.index_sessions(self.qdrant, now=NOW)
        points = {p.payload["session_id"]: p for p in self.upserted()}
        con = sqlite3.connect(self.db)
        con.execute("UPDATE messages SET active = 0, compacted = 1 WHERE session_id = 'compacted'")
        con.execute("UPDATE messages SET active = 0 WHERE session_id = 'rewound'")
        con.commit()
        con.close()
        self.qdrant.scroll.return_value = ([Mock(id=p.id, payload=p.payload) for p in points.values()], None)
        result = await si.index_sessions(self.qdrant, now=NOW + 60)
        self.assertEqual(result["pruned"], 1)
        self.assertEqual(self.qdrant.delete.await_args.kwargs["points_selector"], [points["rewound"].id])

    async def test_changed_title_is_rewritten_redacted(self):
        make_state_db(self.db, [
            ("s1", "user", "pergunta", NOW - 3000),
            ("s1", "assistant", "resposta", NOW - 2990),
        ])
        await si.index_sessions(self.qdrant, now=NOW)
        point = self.upserted()[0]
        con = sqlite3.connect(self.db)
        con.execute("UPDATE sessions SET title = ? WHERE id = 's1'",
                    ("segredo OPENROUTER_API_KEY=sk-or-v1-abcdefghijklmnopqrstuv",))
        con.commit()
        con.close()
        self.qdrant.scroll.return_value = ([Mock(id=point.id, payload=point.payload)], None)
        await si.index_sessions(self.qdrant, now=NOW + 60)
        self.qdrant.delete.assert_not_called()
        self.assertEqual(self.qdrant.set_payload.await_args.kwargs["payload"],
                         {"title": "segredo OPENROUTER_API_KEY=[REDACTED]"})
        self.assertEqual(self.qdrant.set_payload.await_args.kwargs["points"], [point.id])

    async def test_edited_reply_is_reindexed(self):
        make_state_db(self.db, [
            ("s1", "user", "pergunta", NOW - 3000),
            ("s1", "assistant", "VERSAO1", NOW - 2990),
        ])
        first = await si.index_sessions(self.qdrant, now=NOW)
        self.assertEqual(first["indexed"], 1)
        self.assertIn("VERSAO1", self.upserted()[0].payload["text"])
        con = sqlite3.connect(self.db)
        con.execute("UPDATE messages SET content = 'VERSAO2' WHERE id = 2")
        con.commit()
        con.close()
        second = await si.index_sessions(self.qdrant, now=NOW + 60)
        self.assertEqual(second["status"], "idle")
        self.assertEqual(second["reindexed"], 1)
        point = self.upserted()[-1]
        self.assertEqual(point.id, si.point_id("s1", 1))
        self.assertIn("VERSAO2", point.payload["text"])
        self.assertNotIn("VERSAO1", point.payload["text"])
        third = await si.index_sessions(self.qdrant, now=NOW + 120)
        self.assertEqual(third["reindexed"], 0)
        self.assertEqual(self.embed.await_count, 2)

    async def test_only_the_most_recent_exchanges_are_rechecked(self):
        rows = []
        for i in range(4):
            rows += [("s1", "user", f"q{i}", NOW - 9000 + i * 10),
                     ("s1", "assistant", f"a{i}", NOW - 8995 + i * 10)]
        make_state_db(self.db, rows)
        with patch.object(si, "RECHECK_MAX", 2):
            first = await si.index_sessions(self.qdrant, now=NOW)
            self.assertEqual(first["indexed"], 4)
            con = sqlite3.connect(self.db)
            con.execute("UPDATE messages SET content = 'EDITADA' WHERE role = 'assistant'")
            con.commit()
            con.close()
            second = await si.index_sessions(self.qdrant, now=NOW + 60)
        self.assertEqual(second["reindexed"], 2)  # only the last two exchanges
        texts = [p.payload["text"] for p in self.upserted()[4:]]
        self.assertEqual(len(texts), 2)
        self.assertTrue(all("EDITADA" in t for t in texts))
        self.assertTrue(all("a0" not in t and "a1" not in t for t in texts))

    async def test_deleted_reply_does_not_borrow_unindexed_exchange(self):
        make_state_db(self.db, [
            ("s1", "user", "q1", NOW - 3000),
            ("s1", "assistant", "a1", NOW - 2990),
        ])
        await si.index_sessions(self.qdrant, now=NOW)
        q1 = self.upserted()[0].id
        with sqlite3.connect(self.db) as con:
            con.execute("DELETE FROM messages WHERE id = 2")
        # The next question and answer exist but are not yet settled/indexed.
        add_rows(self.db, [
            ("s1", "user", "q2", NOW + 10),
            ("s1", "assistant", "a2", NOW + 20),
        ])
        second = await si.index_sessions(self.qdrant, now=NOW + 60)
        self.assertEqual(second["reindexed"], 0)
        self.assertEqual(second["indexed"], 0)
        self.assertEqual(self.qdrant.delete.await_args.kwargs["points_selector"], [q1])
        self.assertEqual(len(self.upserted()), 1)
        await si.index_sessions(self.qdrant, now=NOW + 1000)
        self.assertEqual([p.payload["text"] for p in self.upserted()],
                         ["User: q1\nAssistant: a1", "User: q2\nAssistant: a2"])

    async def test_replay_respects_deleted_exchange_boundary_while_checkpoint_waits(self):
        make_state_db(self.db, [
            ("s0", "user", "waiting", NOW - 3000),
            ("s1", "user", "q1", NOW - 2990),
            ("s1", "assistant", "a1", NOW - 2980),
        ])
        with patch.object(si, "RECHECK_MAX", 1):
            first = await si.index_sessions(self.qdrant, now=NOW)
            self.assertEqual(first["checkpoint"], 0)
            with sqlite3.connect(self.db) as con:
                con.execute("UPDATE messages SET active = 0 WHERE id = 3")
            add_rows(self.db, [
                ("s1", "user", "q2", NOW - 2000),
                ("s1", "assistant", "a2", NOW - 1990),
            ])
            second = await si.index_sessions(self.qdrant, now=NOW + 60)
            self.assertEqual(second["checkpoint"], 0)
            self.assertEqual(second["reindexed"], 0)
            self.assertEqual(second["indexed"], 1)
            self.assertEqual(self.qdrant.delete.await_args.kwargs["points_selector"],
                             [si.point_id("s1", 2)])
            self.assertEqual([p.payload["text"] for p in self.upserted()],
                             ["User: q1\nAssistant: a1", "User: q2\nAssistant: a2"])
            self.qdrant.delete.reset_mock()
            third = await si.index_sessions(self.qdrant, now=NOW + 120)
            self.assertEqual(third["checkpoint"], 0)
            self.assertEqual(third["indexed"], 0)
            self.assertEqual(third["reindexed"], 0)
            self.qdrant.delete.assert_not_called()
            add_rows(self.db, [("s0", "assistant", "late answer", NOW + 130)])
            fourth = await si.index_sessions(self.qdrant, now=NOW + 1000)
            self.assertEqual(fourth["checkpoint"], 6)
            self.assertEqual(fourth["indexed"], 1)
            self.assertEqual([p.payload["text"] for p in self.upserted()],
                             ["User: q1\nAssistant: a1", "User: q2\nAssistant: a2",
                              "User: waiting\nAssistant: late answer"])

    async def test_recheck_legacy_state_recovers_original_boundary_from_point(self):
        make_state_db(self.db, [
            ("s1", "user", "q1", NOW - 3000),
            ("s1", "assistant", "a1", NOW - 2990),
        ])
        await si.index_sessions(self.qdrant, now=NOW)
        first = self.upserted()[0]
        state = json.loads(Path(self.state_file).read_text())
        state.pop("boundaries", None)
        Path(self.state_file).write_text(json.dumps(state))
        self.qdrant.retrieve.return_value = [Mock(id=first.id, payload=first.payload)]
        with sqlite3.connect(self.db) as con:
            con.execute("DELETE FROM messages WHERE id = 2")
        add_rows(self.db, [
            ("s1", "user", "q2", NOW - 2000),
            ("s1", "assistant", "a2", NOW - 1990),
        ])
        result = await si.index_sessions(self.qdrant, now=NOW + 60)
        self.assertEqual(result["reindexed"], 0)
        self.assertEqual(result["indexed"], 1)
        self.assertEqual(self.qdrant.delete.await_args.kwargs["points_selector"], [first.id])
        self.assertEqual(self.upserted()[-1].payload["text"], "User: q2\nAssistant: a2")

    async def test_legacy_recent_only_missing_or_mismatched_skips_unsafe_recheck(self):
        make_state_db(self.db, [
            ("s1", "user", "q1", NOW - 2990),
            ("s1", "assistant", "a1", NOW - 2980),
        ])
        await si.index_sessions(self.qdrant, now=NOW)
        first = self.upserted()[0]
        state = json.loads(Path(self.state_file).read_text())
        self.assertEqual(state["open"], {})
        state.pop("boundaries", None)
        Path(self.state_file).write_text(json.dumps(state))
        with sqlite3.connect(self.db) as con:
            con.execute("DELETE FROM messages WHERE id = 2")
        for records in ([],
                        [Mock(id=first.id, payload={**first.payload, "last_message_id": "2"})],
                        [Mock(id=first.id, payload={**first.payload, "session_id": "wrong"})],
                        [Mock(id=si.point_id("s2", 1), payload=first.payload)]):
            with self.subTest(records=records):
                self.qdrant.retrieve.return_value = records
                result = await si.index_sessions(self.qdrant, now=NOW + 60)
                self.assertEqual(result["reindexed"], 0)
                self.assertEqual(len(self.upserted()), 1)
                self.qdrant.delete.assert_not_called()
        add_rows(self.db, [
            ("s1", "user", "q2", NOW - 2000),
            ("s1", "assistant", "a2", NOW - 1990),
        ])
        result = await si.index_sessions(self.qdrant, now=NOW + 60)
        self.assertEqual(result["indexed"], 1)
        self.assertEqual(self.upserted()[-1].payload["text"], "User: q2\nAssistant: a2")
        self.qdrant.delete.assert_not_called()
        self.qdrant.retrieve.return_value = [Mock(id=first.id, payload=first.payload)]
        await si.index_sessions(self.qdrant, now=NOW + 60)
        self.assertEqual(self.qdrant.delete.await_args.kwargs["points_selector"], [first.id])

    async def test_legacy_open_hash_for_deleted_point_does_not_halt_ingestion(self):
        make_state_db(self.db, [
            ("s0", "user", "waiting", NOW - 10),
            ("s1", "user", "q1", NOW - 3000),
            ("s1", "assistant", "a1", NOW - 2990),
        ])
        await si.index_sessions(self.qdrant, now=NOW)
        first = self.upserted()[0]
        state = json.loads(Path(self.state_file).read_text())
        # The old worker can delete the point from Qdrant and remove it from
        # recent, while retaining its hash in open behind a pinned checkpoint.
        state.pop("boundaries", None)
        state["recent"].pop(first.id)
        self.assertIn(first.id, state["open"])
        Path(self.state_file).write_text(json.dumps(state))
        with sqlite3.connect(self.db) as con:
            con.execute("DELETE FROM messages WHERE id = 3")
            con.execute("INSERT INTO sessions VALUES (?, ?)", ("s2", "title s2"))
        add_rows(self.db, [
            ("s2", "user", "q2", NOW - 2000),
            ("s2", "assistant", "a2", NOW - 1990),
            ("s0", "assistant", "late", NOW + 10),
        ])
        self.qdrant.retrieve.return_value = []
        with patch.object(si, "ORPHAN_TTL_SECONDS", 100), self.assertLogs(si.logger, level="WARNING") as logs:
            result = await si.index_sessions(self.qdrant, now=NOW + 1000)
        self.assertIn("fresh scan uses legacy grouping", " ".join(logs.output))
        self.assertEqual(result["checkpoint"], 6)
        self.assertEqual([p.payload["text"] for p in self.upserted()],
                         ["User: q1\nAssistant: a1", "User: waiting\nAssistant: late",
                          "User: q2\nAssistant: a2"])
        self.assertEqual(json.loads(Path(self.state_file).read_text())["open"], {})

    async def test_missing_later_question_does_not_attach_its_reply_to_prior_point(self):
        make_state_db(self.db, [
            ("s1", "user", "q1", NOW - 3000),
            ("s1", "assistant", "a1", NOW - 2990),
            ("s1", "user", "q2", NOW - 2000),
            ("s1", "assistant", "a2", NOW - 1990),
        ])
        await si.index_sessions(self.qdrant, now=NOW)
        with sqlite3.connect(self.db) as con:
            con.execute("DELETE FROM messages WHERE id = 3")
        self.qdrant.scroll.return_value = ([Mock(id=p.id, payload=p.payload)
                                            for p in self.upserted()], None)
        result = await si.index_sessions(self.qdrant, now=NOW + 60)
        self.assertEqual(result["pruned"], 1)
        self.assertEqual(result["reindexed"], 0)
        self.assertEqual(len(self.upserted()), 2)

    async def test_checkpoint_inside_indexed_group_does_not_make_another_point(self):
        make_state_db(self.db, [
            ("s1", "user", "q1", NOW - 3000),
            ("s0", "user", "waiting", NOW - 2990),
            ("s1", "user", "followup", NOW - 2980),
            ("s1", "assistant", "a1", NOW - 2970),
            ("s1", "user", "q2", NOW - 2960),
            ("s1", "assistant", "a2", NOW - 2950),
        ])
        with patch.object(si, "RECHECK_MAX", 1), patch.object(si, "READ_BATCH", 6):
            first = await si.index_sessions(self.qdrant, now=NOW)
            self.assertEqual(first["checkpoint"], 1)
            self.assertEqual(first["indexed"], 2)
            second = await si.index_sessions(self.qdrant, now=NOW + 60)
            self.assertEqual(second["checkpoint"], 1)
            self.assertEqual(second["indexed"], 0)
            self.assertEqual(second["reindexed"], 0)
        self.assertEqual([p.id for p in self.upserted()], [si.point_id("s1", 1), si.point_id("s1", 5)])

    async def test_crossing_group_evicted_from_recent_is_removed_with_deleted_reply(self):
        make_state_db(self.db, [
            ("s1", "user", "q1", NOW - 3000),
            ("s0", "user", "waiting", NOW - 2990),
            ("s1", "user", "followup", NOW - 2980),
            ("s1", "assistant", "a1", NOW - 2970),
            ("s1", "user", "q2", NOW - 2960),
            ("s1", "assistant", "a2", NOW - 2950),
        ])
        with patch.object(si, "RECHECK_MAX", 1):
            first = await si.index_sessions(self.qdrant, now=NOW)
            self.assertEqual(first["checkpoint"], 1)
            state = json.loads(Path(self.state_file).read_text())
            q1 = si.point_id("s1", 1)
            self.assertNotIn(q1, state["recent"])
            self.assertIn(q1, state["open"])
            with sqlite3.connect(self.db) as con:
                con.execute("DELETE FROM messages WHERE id = 4")
            result = await si.index_sessions(self.qdrant, now=NOW + 60)
            self.assertEqual(result["indexed"], 0)
            self.assertEqual(result["reindexed"], 0)
            self.assertEqual(self.qdrant.delete.await_args.kwargs["points_selector"], [q1])
            self.qdrant.delete.reset_mock()
            await si.index_sessions(self.qdrant, now=NOW + 120)
            self.qdrant.delete.assert_not_called()
        self.assertEqual([p.id for p in self.upserted()], [q1, si.point_id("s1", 5)])

    async def test_crossing_group_retained_when_recheck_budget_is_exhausted(self):
        make_state_db(self.db, [
            ("s1", "user", "q1", NOW - 3000),
            ("s0", "user", "waiting", NOW - 2990),
            ("s1", "user", "followup", NOW - 2980),
            ("s1", "assistant", "a1", NOW - 2970),
            ("s1", "user", "q2", NOW - 2960),
            ("s1", "assistant", "a2", NOW - 2950),
        ])
        with patch.object(si, "RECHECK_MAX", 1):
            await si.index_sessions(self.qdrant, now=NOW)
            q1 = si.point_id("s1", 1)
            with sqlite3.connect(self.db) as con:
                con.execute("UPDATE messages SET content = 'new a1' WHERE id = 4")
                con.execute("UPDATE messages SET content = 'new a2' WHERE id = 6")
            with patch.object(si, "MAX_EXCHANGES_PER_RUN", 1), patch.object(si, "ORPHAN_TTL_SECONDS", 1):
                second = await si.index_sessions(self.qdrant, now=NOW + 60)
                self.assertEqual(second["checkpoint"], 1)
                self.assertEqual(second["reindexed"], 1)
                self.assertIn(q1, json.loads(Path(self.state_file).read_text())["open"])
                third = await si.index_sessions(self.qdrant, now=NOW + 120)
                self.assertEqual(third["reindexed"], 1)
                self.assertEqual(third["checkpoint"], 6)
        self.assertEqual(self.upserted()[-1].id, q1)
        self.assertEqual(self.upserted()[-1].payload["text"], "User: q1 followup\nAssistant: new a1")

    async def test_deleted_first_question_does_not_reindex_remaining_group_members(self):
        make_state_db(self.db, [
            ("s0", "user", "waiting", NOW - 3000),
            ("s1", "user", "q1", NOW - 2990),
            ("s1", "user", "followup", NOW - 2980),
            ("s1", "assistant", "a1", NOW - 2970),
        ])
        await si.index_sessions(self.qdrant, now=NOW)
        first = self.upserted()[0]
        with sqlite3.connect(self.db) as con:
            con.execute("UPDATE messages SET active = 0 WHERE id = 2")
        self.qdrant.scroll.return_value = ([Mock(id=first.id, payload=first.payload)], None)
        add_rows(self.db, [
            ("s1", "user", "q2", NOW - 2000),
            ("s1", "assistant", "a2", NOW - 1990),
        ])
        second = await si.index_sessions(self.qdrant, now=NOW + 60)
        self.assertEqual(second["pruned"], 1)
        self.assertEqual(second["indexed"], 1)
        self.assertEqual(self.upserted()[-1].payload["text"], "User: q2\nAssistant: a2")
        self.qdrant.scroll.return_value = ([], None)
        with sqlite3.connect(self.db) as con:
            con.execute("DELETE FROM messages WHERE id = 2")
        third = await si.index_sessions(self.qdrant, now=NOW + 120)
        self.assertEqual(third["indexed"], 0)
        self.assertEqual([p.id for p in self.upserted()],
                         [si.point_id("s1", 2), si.point_id("s1", 5)])

    async def test_deleted_reply_of_evicted_recent_point_is_removed_during_replay(self):
        make_state_db(self.db, [
            ("s0", "user", "waiting", NOW - 3000),
            ("s1", "user", "q1", NOW - 2990),
            ("s1", "assistant", "a1", NOW - 2980),
            ("s1", "user", "q2", NOW - 2970),
            ("s1", "assistant", "a2", NOW - 2960),
        ])
        with patch.object(si, "RECHECK_MAX", 1):
            await si.index_sessions(self.qdrant, now=NOW)
            self.assertNotIn(si.point_id("s1", 2),
                             json.loads(Path(self.state_file).read_text())["recent"])
            with sqlite3.connect(self.db) as con:
                con.execute("DELETE FROM messages WHERE id = 3")
            result = await si.index_sessions(self.qdrant, now=NOW + 60)
            self.assertEqual(result["indexed"], 0)
            self.assertEqual(result["reindexed"], 0)
            self.assertEqual(self.qdrant.delete.await_args.kwargs["points_selector"],
                             [si.point_id("s1", 2)])
            self.qdrant.delete.reset_mock()
            await si.index_sessions(self.qdrant, now=NOW + 120)
            self.qdrant.delete.assert_not_called()
        self.assertEqual([p.id for p in self.upserted()], [si.point_id("s1", 2), si.point_id("s1", 4)])

    async def test_late_assistant_turn_after_indexing_stays_with_original_question(self):
        make_state_db(self.db, [
            ("s1", "user", "q1", NOW - 3000),
            ("s1", "assistant", "a1", NOW - 2990),
        ])
        await si.index_sessions(self.qdrant, now=NOW)
        add_rows(self.db, [("s1", "assistant", "late continuation", NOW + 10)])
        result = await si.index_sessions(self.qdrant, now=NOW + 1000)
        self.assertEqual(result["reindexed"], 1)
        self.assertEqual(result["indexed"], 0)
        self.assertEqual(self.upserted()[-1].id, si.point_id("s1", 1))
        self.assertEqual(self.upserted()[-1].payload["text"], "User: q1\nAssistant: a1 late continuation")

    async def test_exchange_that_lost_its_reply_is_removed(self):
        make_state_db(self.db, [
            ("s1", "user", "pergunta", NOW - 3000),
            ("s1", "assistant", "resposta", NOW - 2990),
            ("s1", "user", "outra pergunta", NOW - 2900),
            ("s1", "assistant", "outra resposta", NOW - 2890),
        ])
        await si.index_sessions(self.qdrant, now=NOW)
        point = self.upserted()[0]
        con = sqlite3.connect(self.db)
        con.execute("DELETE FROM messages WHERE id = 2")
        con.commit()
        con.close()
        result = await si.index_sessions(self.qdrant, now=NOW + 60)
        self.assertEqual(result["status"], "idle")
        self.assertEqual(self.qdrant.delete.await_args.kwargs["points_selector"], [point.id])
        self.qdrant.delete.reset_mock()
        await si.index_sessions(self.qdrant, now=NOW + 120)
        self.qdrant.delete.assert_not_called()


class RecallTests(unittest.TestCase):
    def test_semantic_hits_come_first_one_per_session(self):
        semantic = [{"session_id": "a", "title": "Backups", "when": "2026-12-01 10:00",
                     "text": "User: ...", "score": 0.71}]
        keyword = [{"session_id": "a", "title": "Backups", "when": "", "snippet": "x"},
                   {"session_id": "b", "title": "Other", "when": "", "snippet": "y"}]
        merged = hooks._merge_session_results(semantic, keyword)
        self.assertEqual([m["session_id"] for m in merged], ["a", "b"])
        self.assertEqual(merged[0]["match"], "semantic")

    def test_paraphrased_question_recalls_past_conversation(self):
        # No word in common with the stored exchange: only meaning links them.
        hit = {"session_id": "old", "title": "Servidor", "when": "2026-12-01 10:00",
               "text": "User: Como configuro o backup do servidor?\nAssistant: Use restic com um timer diário.",
               "score": 0.62}  # near the gate: token-overlap pruning would drop it
        strong_fabric = {"id": "f1", "summary": "what tool keeps copies of my files safe", "agent": "t"}
        old_tokens = hooks._last_query_tokens
        hooks._last_query_tokens = set()
        hooks._injected_sessions.clear()
        try:
            with patch.object(hooks.state, "recall", return_value=[strong_fabric]), \
                 patch.object(hooks.state, "log_recall"), \
                 patch.object(hooks, "_semantic_recall", return_value=([], None, [hit])) as sem, \
                 patch.object(hooks, "_search_sessions", return_value=[]), \
                 patch.object(hooks, "_search_facts", return_value=[]):
                result = hooks.pre_llm_call(session_id="now", user_message="what tool keeps copies of my files safe",
                                            is_first_turn=True)
        finally:
            hooks._last_query_tokens = old_tokens
        self.assertEqual(sem.call_args.kwargs["session_id"], "now")
        context = result["context"]
        self.assertIn("[sessions]", context)
        self.assertIn("restic", context)
        self.assertIn("semantic 0.62", context)

    def test_session_search_request_gates_and_excludes_current(self):
        response = Mock(status_code=200)
        response.json.return_value = {"result": {"points": [
            {"id": "p", "score": 0.8, "payload": {"session_id": "old", "title": "T",
                                                   "timestamp": "2026-12-01T10:00:00+00:00",
                                                   "text": "User: q\nAssistant: a"}}]}}
        with patch.object(ce.requests, "post", return_value=response) as post:
            hits = ce.search_sessions_semantic([0.1], exclude_session_id="now", top_k=2, score_threshold=0.6)
        body = post.call_args.kwargs["json"]
        self.assertTrue(post.call_args.args[0].endswith(f"/collections/{ce.SESSION_COLLECTION}/points/query"))
        self.assertEqual(body["score_threshold"], 0.6)
        self.assertEqual(body["filter"]["must_not"][0]["match"]["value"], "now")
        self.assertEqual(hits[0]["when"], "2026-12-01 10:00")
        self.assertEqual(hits[0]["match"], "semantic")

    def test_session_search_without_collection_or_vector_is_empty(self):
        with patch.object(ce.requests, "post", return_value=Mock(status_code=404)):
            self.assertEqual(ce.search_sessions_semantic([0.1]), [])
        self.assertEqual(ce.search_sessions_semantic(None), [])

    def test_semantic_hits_of_sessions_out_of_view_are_dropped(self):
        # The index is refreshed every ten minutes; a session deleted, hidden
        # or archived in Hermes meanwhile must not be recalled.
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "state.db"
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, archived INTEGER NOT NULL DEFAULT 0, "
                        "auto_archived INTEGER NOT NULL DEFAULT 0, hidden INTEGER NOT NULL DEFAULT 0)")
            con.executemany("INSERT INTO sessions VALUES (?, ?, ?, ?)",
                            [("kept", 0, 0, 0), ("archived", 1, 0, 0), ("hidden", 0, 0, 1), ("swept", 1, 1, 0)])
            con.commit()
            con.close()
            enhancer = Mock()
            enhancer.embed_query_with_status.return_value = Mock(vector=[0.1], error=None)
            enhancer.search_with_fallback.return_value = ([], "hybrid", 1, 1)
            enhancer.search_sessions_semantic.return_value = [
                {"session_id": sid, "text": sid}
                for sid in ("kept", "archived", "hidden", "swept", "deleted")]
            with patch.object(hooks, "_resolve_state_db", return_value=db), \
                 patch.object(hooks, "_load_context_enhancer", return_value=enhancer):
                _wiki, error, sessions = hooks._semantic_recall("pergunta", session_id="now")
        self.assertIsNone(error)
        self.assertEqual([h["session_id"] for h in sessions], ["kept", "swept"])

    def test_keyword_search_skips_sessions_out_of_view(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "state.db"
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT, started_at REAL, "
                        "archived INTEGER NOT NULL DEFAULT 0, auto_archived INTEGER NOT NULL DEFAULT 0, "
                        "hidden INTEGER NOT NULL DEFAULT 0)")
            con.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT)")
            con.execute("CREATE VIRTUAL TABLE messages_fts USING fts5(content)")
            con.executemany("INSERT INTO sessions (id, title, started_at) VALUES (?, ?, ?)",
                            [("kept", "Mantida", 1.0), ("archived", "Arquivada", 2.0),
                             ("hidden", "Oculta", 3.0), ("swept", "Varrida", 4.0)])
            con.execute("UPDATE sessions SET archived = 1 WHERE id = 'archived'")
            con.execute("UPDATE sessions SET hidden = 1 WHERE id = 'hidden'")
            con.execute("UPDATE sessions SET archived = 1, auto_archived = 1 WHERE id = 'swept'")
            for i, sid in enumerate(("kept", "archived", "hidden", "swept"), start=1):
                con.execute("INSERT INTO messages VALUES (?, ?, 'user', ?)", (i, sid, f"backup do servidor {sid}"))
                con.execute("INSERT INTO messages_fts (rowid, content) VALUES (?, ?)",
                            (i, f"backup do servidor {sid}"))
            con.commit()
            con.close()
            with patch.object(hooks, "_resolve_state_db", return_value=db):
                hits = hooks._search_sessions("backup do servidor", "current", top_k=5)
        self.assertEqual(sorted(h["session_id"] for h in hits), ["kept", "swept"])


if __name__ == "__main__":
    unittest.main()
