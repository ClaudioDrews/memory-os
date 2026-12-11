"""Offline tests: the FTS query tokens do not depend on set order (v0.4.0, D12).

``_tokenize`` returns a set, and the order in which a process iterates a set of
strings depends on its hash seed. Session and fact recall kept the first eight
tokens of that set, so the same question built a different FTS query in every
process and could miss the session that held the answer.

Both layers now build the query from the question's own content words (F1, and
the same rule for the fact layer after the retest): function, generic and
instruction words are dropped, so "where", "does", "new" and "write" never
reach the query.
"""
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts'), str(ROOT / 'docker/worker')]
from icarus import hooks  # noqa: E402

# Eleven content tokens of four letters or more, one of them repeated, plus a
# three-letter one that the FTS query drops.
TEXT = ("Where does the nightly restic backup write the encrypted backup "
        "snapshot for the new project Garca?")
TOKENS = ["where", "does", "nightly", "restic", "backup", "write",
          "encrypted", "snapshot"]
# What both layers keep: "where", "does" and "new" are function or generic
# words, "write" is an instruction word ("write a sentence").
CONTENT_TOKENS = ["nightly", "restic", "backup", "encrypted", "snapshot",
                  "project", "garca"]
# The same question with more content words, so the eight-token cap binds.
LONG_TEXT = (TEXT[:-1] + " on the cluster Mirante with helm and kubectl?")
LONG_TOKENS = ["nightly", "restic", "backup", "encrypted", "snapshot",
               "project", "garca", "cluster"]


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


def fts_tokens(search):
    """The tokens ``search`` builds its FTS5 query from."""
    statements = []
    with patch("sqlite3.connect", lambda *a, **k: _RecordingConnection(statements)):
        search()
    params = next(p for sql, p in statements if "MATCH ?" in sql)
    return params[0].split(" OR ")


@contextlib.contextmanager
def temporary_profile():
    """A profile whose databases exist but are never opened (connect is faked)."""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        (home / "memory_store.db").touch()
        with patch.object(hooks, "_resolve_state_db", return_value=home / "state.db"), \
             patch.object(hooks.state, "hermes_home", lambda: home):
            yield


def session_tokens(text=TEXT):
    with temporary_profile():
        return fts_tokens(lambda: hooks._search_sessions(text))


def fact_tokens(text=TEXT):
    with temporary_profile():
        return fts_tokens(lambda: hooks._search_facts(text))


class TokenOrderTests(unittest.TestCase):
    def test_session_search_uses_the_first_eight_tokens_in_text_order(self):
        self.assertEqual(session_tokens(), CONTENT_TOKENS)
        self.assertEqual(session_tokens(LONG_TEXT), LONG_TOKENS)

    def test_fact_search_uses_the_first_eight_tokens_in_text_order(self):
        self.assertEqual(fact_tokens(), CONTENT_TOKENS)
        self.assertEqual(fact_tokens(LONG_TEXT), LONG_TOKENS)

    def test_the_same_text_gives_the_same_tokens_twice(self):
        self.assertEqual(session_tokens(), session_tokens())
        self.assertEqual(fact_tokens(), fact_tokens())

    def test_tokens_do_not_depend_on_the_hash_seed(self):
        # A fresh process with another hash seed must build the same query.
        with tempfile.TemporaryDirectory() as tmp:
            for seed in ("1", "2", "12345"):
                env = {"PATH": os.environ.get("PATH", ""), "PYTHONHASHSEED": seed,
                       "PYTHONDONTWRITEBYTECODE": "1", "HERMES_HOME": tmp}
                out = subprocess.run(
                    [sys.executable, str(ROOT / "tests" / "test_token_order.py"), "--tokens"],
                    capture_output=True, text=True, env=env, cwd=ROOT)
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertEqual(json.loads(out.stdout), LONG_TOKENS, seed)

    def test_tokenize_still_returns_the_same_set(self):
        self.assertEqual(hooks._tokenize(TEXT),
                         set(TOKENS) | {"new", "project", "garca"})


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--tokens":
        print(json.dumps(session_tokens(LONG_TEXT)))
    else:
        unittest.main()
