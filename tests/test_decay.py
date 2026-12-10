"""Offline tests for decay working end to end (v0.4.0).

The decay scanner archives stale AI-generated points. Before v0.4.0 it was
never scheduled, recall still returned archived points, and Icarus recall
never refreshed last_accessed_at, so a point in daily use could decay.
"""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts'), str(ROOT / 'docker/worker')]
from icarus import hooks  # noqa: E402
from scripts import context_enhancer as ce  # noqa: E402
import hermes_env  # noqa: E402


def ok_response(points):
    r = Mock(status_code=200)
    r.raise_for_status = Mock()
    r.json.return_value = {"result": {"points": points}}
    return r


class ArchivedPointsTests(unittest.TestCase):
    def bodies(self, **kwargs):
        point = {"id": "p1", "score": 0.9, "payload": {"text": "t", "title": "T"}}
        with patch.object(ce.requests, "post", return_value=ok_response([point])) as post:
            ce.search_with_fallback(query_text="backup", score_threshold=0.1, top_k=2, **kwargs)
        return [c.kwargs["json"] for c in post.call_args_list]

    def test_hybrid_query_excludes_archived_points(self):
        body = self.bodies(dense_vector=[0.1], sparse_vector=([1], [1.0]))[0]
        self.assertEqual(body["filter"], ce.NOT_ARCHIVED)
        self.assertTrue(all(p["filter"] == ce.NOT_ARCHIVED for p in body["prefetch"]))

    def test_dense_query_excludes_archived_points(self):
        body = self.bodies(dense_vector=[0.1], sparse_vector=None)[0]
        self.assertEqual(body["filter"], ce.NOT_ARCHIVED)
        self.assertEqual(ce.NOT_ARCHIVED["must_not"][0]["key"], "archived")


class LastAccessTests(unittest.TestCase):
    def test_recall_refreshes_last_accessed_at(self):
        enhancer = Mock()
        enhancer.embed_query_with_status.return_value = Mock(vector=[0.1], error=None)
        enhancer.embed_query_sparse.return_value = None
        enhancer.search_with_fallback.return_value = ([{"id": "p1"}, {"id": "p2"}], "dense-only", 1, 1)
        enhancer.search_sessions_semantic.return_value = []
        with patch.object(hooks, "_load_context_enhancer", return_value=enhancer):
            hooks._semantic_recall("backup", session_id="s")
        enhancer.update_last_accessed_at.assert_called_once_with(["p1", "p2"])

    def test_lexical_fallback_does_not_touch_qdrant(self):
        enhancer = Mock()
        enhancer.embed_query_with_status.return_value = Mock(vector=None, error="embedding_timeout")
        enhancer.embed_query_sparse.return_value = None
        enhancer.search_with_fallback.return_value = ([{"id": "vault.md"}], "lexical", 0, 1)
        with patch.object(hooks, "_load_context_enhancer", return_value=enhancer):
            hooks._semantic_recall("backup", session_id="s")
        enhancer.update_last_accessed_at.assert_not_called()


class ProfileEnvTests(unittest.TestCase):
    def test_cron_scripts_read_the_profile_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, ".env").write_text(
                '# comment\nQDRANT_URL="http://127.0.0.1:7333"\nexport COLLECTION_NAME=kb2\nKEEP=from-file\n')
            env = {"HERMES_HOME": tmp, "KEEP": "from-environment"}
            with patch.dict(os.environ, env, clear=False):
                os.environ.pop("QDRANT_URL", None)
                os.environ.pop("COLLECTION_NAME", None)
                hermes_env.load_profile_env()
                self.assertEqual(os.environ["QDRANT_URL"], "http://127.0.0.1:7333")
                self.assertEqual(os.environ["COLLECTION_NAME"], "kb2")
                self.assertEqual(os.environ["KEEP"], "from-environment")


if __name__ == "__main__":
    unittest.main()
