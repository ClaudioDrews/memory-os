"""Offline tests: hybrid wiki results are gated by dense cosine (v0.4.0).

RRF fusion returns the top of the dense and BM25 lists whatever their scores,
so before v0.4.0 an unrelated question still received wiki chunks.
"""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts')]
from scripts import context_enhancer as ce  # noqa: E402


def response(points):
    r = Mock(status_code=200)
    r.raise_for_status = Mock()
    r.json.return_value = {"result": {"points": points}}
    return r


HYBRID = [{"id": "p1", "score": 0.5, "payload": {"text": "restic backups", "title": "Backups"}},
          {"id": "p2", "score": 0.33, "payload": {"text": "de um para outro", "title": "Notes"}}]


class HybridGateTests(unittest.TestCase):
    def search(self, gate_response):
        side = [response(HYBRID), gate_response, response([])]
        with patch.object(ce.requests, "post", side_effect=side) as post:
            results, level, _q, _f = ce.search_with_fallback(
                dense_vector=[0.1], sparse_vector=([1], [1.0]), query_text="q",
                top_k=2, score_threshold=0.55)
        return results, level, post

    def test_only_results_above_the_cosine_threshold_remain(self):
        results, level, post = self.search(response([{"id": "p1", "score": 0.71}, {"id": "p2", "score": 0.31}]))
        self.assertEqual([r["id"] for r in results], ["p1"])
        self.assertEqual(level, "hybrid")
        self.assertAlmostEqual(results[0]["score"], 0.71)
        gate_body = post.call_args_list[1].kwargs["json"]
        self.assertEqual(gate_body["filter"]["must"][0]["has_id"], ["p1", "p2"])

    def test_unrelated_question_gets_nothing(self):
        results, _level, post = self.search(response([{"id": "p1", "score": 0.2}, {"id": "p2", "score": 0.1}]))
        # The dense-only retry also applies the threshold and finds nothing,
        # and Qdrant answered, so no lexical fallback runs either.
        self.assertEqual(results, [])
        self.assertEqual(_level, "dense-only")
        with patch.object(ce, "lexical_search_in_vault") as lexical:
            self.search(response([{"id": "p1", "score": 0.2}]))
        lexical.assert_not_called()

    def test_gate_failure_keeps_results(self):
        broken = Mock(status_code=500)
        broken.raise_for_status.side_effect = RuntimeError("qdrant 500")
        results, _level, _post = self.search(broken)
        self.assertEqual([r["id"] for r in results], ["p1", "p2"])


if __name__ == "__main__":
    unittest.main()
