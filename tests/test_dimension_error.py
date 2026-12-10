"""Offline tests: a vector-size rejection from Qdrant is explained (v0.4.0, D10).

Switching EMBEDDING_MODEL/EMBEDDING_DIMS without re-indexing makes Qdrant
reject every query with HTTP 400 ("Vector dimension error: expected dim: 1024,
got 4096"). Retrieval failed open to lexical search, the turn got a few
characters of FTS context, and nothing said why.
"""
import contextlib
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts')]
from scripts import context_enhancer as ce  # noqa: E402

DIMENSION_ERROR = "Bad request: Vector dimension error: expected dim: 1024, got 768"
OTHER_ERROR = "Bad request: Filter error: unknown field 'foo'"


def rejected(message, as_json=True):
    """A Qdrant response with status 400 and the given error message."""
    body = {"status": {"error": message}, "time": 0.001}
    resp = Mock(status_code=400)
    resp.text = json.dumps(body) if as_json else message
    if as_json:
        resp.json.return_value = body
    else:
        resp.json.side_effect = ValueError("not JSON")
    resp.raise_for_status.side_effect = requests.HTTPError("400 Client Error: Bad Request")
    return resp


def explanation(err):
    """The [CE-WARNING] lines that explain a vector-size rejection."""
    return [line for line in err.splitlines()
            if "[CE-WARNING]" in line and "EMBEDDING_DIMS" in line]


class DimensionErrorTests(unittest.TestCase):
    def setUp(self):
        self._saved = (ce.EMBEDDING_DIMS, ce.EMBEDDING_MODEL)
        self.addCleanup(self._restore)
        ce.EMBEDDING_DIMS = 768
        ce.EMBEDDING_MODEL = "nomic-embed-text"

    def _restore(self):
        ce.EMBEDDING_DIMS, ce.EMBEDDING_MODEL = self._saved

    def assert_explains(self, line, collection):
        self.assertIn(collection, line)
        self.assertIn("EMBEDDING_DIMS=768", line)
        self.assertIn("EMBEDDING_MODEL=nomic-embed-text", line)
        self.assertIn("expected dim: 1024, got 768", line)
        self.assertIn("re-index", line.lower())

    def test_knowledge_base_search_explains_the_mismatch(self):
        err = io.StringIO()
        with patch.object(ce.requests, "post", return_value=rejected(DIMENSION_ERROR)), \
             contextlib.redirect_stderr(err):
            results = ce.search_knowledge_base([0.1])
        self.assertEqual(results, [])
        lines = explanation(err.getvalue())
        self.assertEqual(len(lines), 1)
        self.assert_explains(lines[0], ce.COLLECTION)

    def test_fallback_search_explains_the_mismatch(self):
        err = io.StringIO()
        with patch.object(ce.requests, "post", return_value=rejected(DIMENSION_ERROR)), \
             patch.object(ce, "lexical_search_in_vault", return_value=[]), \
             patch.object(ce, "sqlite_keyword_search", return_value=[]), \
             contextlib.redirect_stderr(err):
            results, level, _q, _f = ce.search_with_fallback(
                dense_vector=[0.1], sparse_vector=([1], [1.0]), query_text="q")
        # Fail-open is kept: no results, and the hook reports the level.
        self.assertEqual(results, [])
        self.assertEqual(level, "none")
        lines = explanation(err.getvalue())
        self.assertEqual(len(lines), 1)
        self.assert_explains(lines[0], ce.COLLECTION)

    def test_session_search_explains_the_mismatch(self):
        err = io.StringIO()
        with patch.object(ce, "SESSION_COLLECTION", "sessions_under_test"), \
             patch.object(ce.requests, "post", return_value=rejected(DIMENSION_ERROR)), \
             contextlib.redirect_stderr(err):
            hits = ce.search_sessions_semantic([0.1])
        self.assertEqual(hits, [])
        lines = explanation(err.getvalue())
        self.assertEqual(len(lines), 1)
        self.assert_explains(lines[0], "sessions_under_test")

    def test_a_plain_text_body_is_explained_too(self):
        err = io.StringIO()
        with patch.object(ce.requests, "post", return_value=rejected(DIMENSION_ERROR, as_json=False)), \
             contextlib.redirect_stderr(err):
            ce.search_knowledge_base([0.1])
        lines = explanation(err.getvalue())
        self.assertEqual(len(lines), 1)
        self.assert_explains(lines[0], ce.COLLECTION)

    def test_an_unrelated_bad_request_is_not_explained_as_a_size_mismatch(self):
        err = io.StringIO()
        with patch.object(ce.requests, "post", return_value=rejected(OTHER_ERROR)), \
             patch.object(ce, "lexical_search_in_vault", return_value=[]), \
             patch.object(ce, "sqlite_keyword_search", return_value=[]), \
             contextlib.redirect_stderr(err):
            self.assertEqual(ce.search_knowledge_base([0.1]), [])
            ce.search_with_fallback(dense_vector=[0.1], sparse_vector=([1], [1.0]), query_text="q")
            self.assertEqual(ce.search_sessions_semantic([0.1]), [])
        self.assertEqual(explanation(err.getvalue()), [])


if __name__ == "__main__":
    unittest.main()
